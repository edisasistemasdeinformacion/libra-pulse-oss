# Tests del servidor HTTP de pulse-oauth: servidor real en un puerto libre y Grafana falso.
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import base64
import hashlib
import html
import http.client
import json
import logging
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth import servidor as srv  # noqa: E402
from pulse_oauth import __main__ as principal  # noqa: E402
from pulse_oauth.estado import TODOS, EstadoTokens  # noqa: E402
from pulse_oauth.grafana import EstadoUsuario, GrafanaNoDisponible, UsuarioGrafana  # noqa: E402
from pulse_oauth.servidor import Config, crear_servidor  # noqa: E402
from pulse_oauth.tokens import SEGUNDOS_SESION_MAXIMA, _b64url, _firmar, emitir  # noqa: E402

URL = "https://pulse-cliente.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
CLAVE = "clave-Buena-1234"
MENSAJE_GENERICO = srv.MENSAJE_LOGIN_FALLIDO


class GrafanaFalso:
    """Mismos métodos que pulse_oauth.grafana.Grafana. Con `caido`, los dos lanzan GrafanaNoDisponible."""

    def __init__(self):
        self.activos = {"uxiop": 7}  # login -> id en Grafana
        self.actualizados = {}  # login -> updatedAt de Grafana (epoch); sin entrada, None
        self.validaciones = []
        self.caido = False

    def validar_password(self, usuario, password):
        self.validaciones.append(usuario)
        if self.caido:
            raise GrafanaNoDisponible("URLError: <urlopen error [Errno 111] Connection refused>")
        if usuario.lower() in ("uxiop", "uxio@edisa.com") and password == CLAVE and "uxiop" in self.activos:
            return UsuarioGrafana("uxiop", self.activos["uxiop"])
        return None

    def cuenta(self, login_o_email):
        # Aparte de `caido`: así se prueban por separado la consulta de la cuenta y la contraseña
        if getattr(self, "caido_cuenta", False):
            raise GrafanaNoDisponible("HTTP 503")
        if login_o_email.lower() in ("uxiop", "uxio@edisa.com") and "uxiop" in self.activos:
            return UsuarioGrafana("uxiop", self.activos["uxiop"])
        return None

    def estado_usuario(self, login, uid):
        if self.caido:
            raise GrafanaNoDisponible("HTTP 503")
        activo = self.activos.get(login) == uid
        return EstadoUsuario(activo, self.actualizados.get(login) if activo else None)


class Banco:
    """Arranca y para servidores reales en 127.0.0.1 con un puerto libre. El estado persistente va en un
    directorio temporal propio y se conserva entre parar() y arrancar(), como /data entre reinicios."""

    def __init__(self, config, grafana):
        self.config = config
        self.grafana = grafana
        self.fichero_estado = os.path.join(tempfile.mkdtemp(prefix="pulse-oauth-"), "pulse-oauth", "estado.db")
        self.estado = None
        self._servidor = None
        self._hilo = None
        self.arrancar()

    def arrancar(self):
        self.estado = EstadoTokens(self.fichero_estado)
        self._servidor = crear_servidor(self.config, self.grafana, ("127.0.0.1", 0), self.estado)
        self.puerto = self._servidor.server_address[1]
        self._hilo = threading.Thread(target=self._servidor.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._hilo.start()

    def parar(self):
        if self._servidor is not None:
            self._servidor.shutdown()
            self._servidor.server_close()
            self._hilo.join(5)
            self._servidor = None
            self.estado.cerrar()

    def pedir(self, metodo, ruta, cuerpo=None, cabeceras=None):
        """(status, cabeceras, cuerpo) sin seguir redirecciones."""
        conexion = http.client.HTTPConnection("127.0.0.1", self.puerto, timeout=10)
        try:
            if isinstance(cuerpo, dict):
                cuerpo = urlencode(cuerpo)
            datos = cuerpo.encode("utf-8") if isinstance(cuerpo, str) else cuerpo
            cab = dict(cabeceras or {})
            if datos is not None and "Content-Type" not in cab:
                cab["Content-Type"] = "application/x-www-form-urlencoded"
            conexion.request(metodo, ruta, body=datos, headers=cab)
            r = conexion.getresponse()
            return r.status, r.headers, r.read()
        finally:
            conexion.close()


def config(**cambios):
    datos = {"url_publica": URL, "secreto": b"s" * 32, "redirecciones_extra": (), "ip_confiable": False}
    datos.update(cambios)
    return Config(**datos)


@pytest.fixture
def banco():
    b = Banco(config(), GrafanaFalso())
    yield b
    b.parar()


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def registrar(b, redirect=REDIRECT, **extra):
    datos = {"redirect_uris": [redirect], "client_name": "Claude"}
    datos.update(extra)
    status, cab, cuerpo = b.pedir("POST", "/register", json.dumps(datos), {"Content-Type": "application/json"})
    assert status == 201, cuerpo
    return json.loads(cuerpo)


def ruta_authorize(client_id, challenge, redirect=REDIRECT, state="estado-cliente-42", **extra):
    p = {
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
    }
    p.update(extra)
    return "/authorize?" + urlencode({k: v for k, v in p.items() if v is not None})


def campo_peticion(pagina):
    m = re.search(r'name="peticion" value="([^"]+)"', pagina)
    assert m, pagina
    return html.unescape(m.group(1))


def formulario(b, client_id, challenge, **extra):
    status, cab, cuerpo = b.pedir("GET", ruta_authorize(client_id, challenge, **extra))
    assert status == 200, cuerpo
    return campo_peticion(cuerpo.decode("utf-8"))


def login(b, peticion, usuario="uxiop", password=CLAVE, cabeceras=None):
    return b.pedir("POST", "/authorize", {"peticion": peticion, "usuario": usuario, "password": password}, cabeceras)


def codigo_de(cab):
    destino = cab["Location"]
    assert destino.startswith(REDIRECT + "?"), destino
    return parse_qs(urlsplit(destino).query)


def canjear(b, client_id, code, verifier, **extra):
    datos = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
             "client_id": client_id, "redirect_uri": REDIRECT}
    datos.update(extra)
    status, cab, cuerpo = b.pedir("POST", "/token", datos)
    return status, cab, json.loads(cuerpo)


def renovar(b, client_id, refresh):
    status, cab, cuerpo = b.pedir("POST", "/token", {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
    return status, cab, json.loads(cuerpo)


def verificar(b, token):
    return b.pedir("GET", "/oauth/verificar", cabeceras={"Authorization": "Bearer " + token})


def flujo(b, usuario="uxiop"):
    """Flujo completo hasta los tokens. Devuelve (cliente, tokens, code, verifier)."""
    cliente = registrar(b)
    verifier, challenge = pkce()
    peticion = formulario(b, cliente["client_id"], challenge)
    status, cab, _ = login(b, peticion, usuario=usuario)
    assert status == 302
    code = codigo_de(cab)["code"][0]
    status, _, tokens = canjear(b, cliente["client_id"], code, verifier)
    assert status == 200, tokens
    return cliente, tokens, code, verifier


# --- Metadatos -------------------------------------------------------------------------


def test_metadatos(banco):
    status, cab, cuerpo = banco.pedir("GET", "/.well-known/oauth-authorization-server")
    assert status == 200
    meta = json.loads(cuerpo)
    assert meta["issuer"] == URL
    assert meta["authorization_endpoint"] == URL + "/authorize"
    assert meta["token_endpoint"] == URL + "/token"
    assert meta["registration_endpoint"] == URL + "/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert meta["response_types_supported"] == ["code"]
    assert set(meta["token_endpoint_auth_methods_supported"]) == {"none", "client_secret_post", "client_secret_basic"}
    for ruta in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        status, _, cuerpo = banco.pedir("GET", ruta)
        assert status == 200
        recurso = json.loads(cuerpo)
        assert recurso["resource"] == URL + "/mcp"
        assert recurso["authorization_servers"] == [URL]
    status, _, cuerpo = banco.pedir("GET", "/.well-known/oauth-authorization-server/mcp")
    assert status == 200 and json.loads(cuerpo)["issuer"] == URL


def test_ruta_desconocida_404(banco):
    assert banco.pedir("GET", "/no-existe")[0] == 404
    assert banco.pedir("POST", "/no-existe", "x=1")[0] == 404


# --- Flujo -----------------------------------------------------------------------------


def test_flujo_completo(banco):
    cliente = registrar(banco)
    verifier, challenge = pkce()
    status, cab, cuerpo = banco.pedir("GET", ruta_authorize(cliente["client_id"], challenge))
    assert status == 200
    assert cab["Content-Type"].startswith("text/html")
    pagina = cuerpo.decode("utf-8")
    assert "LIBRA Pulse" in pagina and "<script" not in pagina.lower()
    status, cab, _ = login(banco, campo_peticion(pagina))
    assert status == 302
    p = codigo_de(cab)
    assert p["state"] == ["estado-cliente-42"]
    status, cab, tokens = canjear(banco, cliente["client_id"], p["code"][0], verifier)
    assert status == 200
    assert cab["Cache-Control"] == "no-store" and cab["Pragma"] == "no-cache"
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
    assert tokens["access_token"] and tokens["refresh_token"]
    status, cab, cuerpo = verificar(banco, tokens["access_token"])
    assert status == 200 and cab["X-Pulse-Usuario"] == "uxiop"


def test_sin_state_redirige_sin_state(banco):
    cliente = registrar(banco)
    verifier, challenge = pkce()
    peticion = formulario(banco, cliente["client_id"], challenge, state=None)
    status, cab, _ = login(banco, peticion)
    assert status == 302
    assert "state" not in codigo_de(cab)


def test_codigo_un_solo_uso(banco):
    cliente, tokens, code, verifier = flujo(banco)
    status, cab, error = canjear(banco, cliente["client_id"], code, verifier)
    assert status == 400 and error["error"] == "invalid_grant"
    assert cab["Cache-Control"] == "no-store"


def test_pkce_malo(banco):
    cliente = registrar(banco)
    verifier, challenge = pkce()
    status, cab, _ = login(banco, formulario(banco, cliente["client_id"], challenge))
    code = codigo_de(cab)["code"][0]
    status, _, error = canjear(banco, cliente["client_id"], code, pkce()[0])
    assert status == 400 and error["error"] == "invalid_grant"
    # Un intento fallido consume el código: ni con el verifier bueno vale ya
    status, _, error = canjear(banco, cliente["client_id"], code, verifier)
    assert status == 400 and error["error"] == "invalid_grant"


def test_codigo_de_otro_cliente(banco):
    cliente = registrar(banco)
    otro = registrar(banco, client_name="Otro")  # mismo nombre y segundo darían el mismo client_id
    verifier, challenge = pkce()
    _, cab, _ = login(banco, formulario(banco, cliente["client_id"], challenge))
    code = codigo_de(cab)["code"][0]
    status, _, error = canjear(banco, otro["client_id"], code, verifier)
    assert status == 400 and error["error"] == "invalid_grant"


def test_codigo_con_otra_redirect_uri(banco):
    cliente = registrar(banco)
    verifier, challenge = pkce()
    _, cab, _ = login(banco, formulario(banco, cliente["client_id"], challenge))
    code = codigo_de(cab)["code"][0]
    status, _, error = canjear(banco, cliente["client_id"], code, verifier, redirect_uri="http://localhost:9999/cb")
    assert status == 400 and error["error"] == "invalid_grant"


def test_codigo_caduca():
    codigos = srv.Codigos()
    code = codigos.guardar({"login": "uxiop"}, ahora=1000)
    assert codigos.canjear(code, ahora=1000 + 301) is None
    code = codigos.guardar({"login": "uxiop"}, ahora=1000)
    assert codigos.canjear(code, ahora=1299)["login"] == "uxiop"
    assert codigos.canjear(code, ahora=1299) is None


def test_renovacion_rota(banco):
    cliente, tokens, _, _ = flujo(banco)
    status, cab, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 200, nuevos
    assert cab["Cache-Control"] == "no-store"
    assert nuevos["refresh_token"] != tokens["refresh_token"]
    assert nuevos["access_token"] != tokens["access_token"]
    assert nuevos["expires_in"] == 3600 and nuevos["token_type"] == "Bearer"
    assert verificar(banco, nuevos["access_token"])[0] == 200
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"
    # El nuevo sigue valiendo
    assert renovar(banco, cliente["client_id"], nuevos["refresh_token"])[0] == 200


def test_renovacion_de_otro_cliente(banco):
    cliente, tokens, _, _ = flujo(banco)
    otro = registrar(banco, client_name="Otro")  # mismo nombre y segundo darían el mismo client_id
    status, _, error = renovar(banco, otro["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"


def test_token_de_acceso_no_renueva(banco):
    cliente, tokens, _, _ = flujo(banco)
    status, _, error = renovar(banco, cliente["client_id"], tokens["access_token"])
    assert status == 400 and error["error"] == "invalid_grant"
    # Y el de renovación no vale como acceso
    assert verificar(banco, tokens["refresh_token"])[0] == 401


def test_reinicio_conserva_tokens(banco):
    cliente, tokens, _, _ = flujo(banco)
    banco.parar()
    banco.arrancar()
    status, cab, _ = verificar(banco, tokens["access_token"])
    assert status == 200 and cab["X-Pulse-Usuario"] == "uxiop"
    status, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 200 and nuevos["access_token"]


def test_otro_secreto_invalida_todo(banco):
    cliente, tokens, _, _ = flujo(banco)
    banco.parar()
    banco.config = config(secreto=b"otro" * 8)
    banco.arrancar()
    assert verificar(banco, tokens["access_token"])[0] == 401
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 401 and error["error"] == "invalid_client"


# --- /authorize ------------------------------------------------------------------------


def test_redirect_no_permitida(banco):
    # El registro no la admite
    status, cab, cuerpo = banco.pedir("POST", "/register", json.dumps({"redirect_uris": ["https://evil.example/cb"]}), {"Content-Type": "application/json"})
    assert status == 400 and json.loads(cuerpo)["error"] == "invalid_redirect_uri"
    assert cab["Cache-Control"] == "no-store"
    # Ni /authorize con un cliente válido: error en la página, nunca redirigir
    cliente = registrar(banco)
    _, challenge = pkce()
    status, cab, _ = banco.pedir("GET", ruta_authorize(cliente["client_id"], challenge, redirect="https://evil.example/cb"))
    assert status == 400 and "Location" not in cab


def test_authorize_client_id_malo(banco):
    _, challenge = pkce()
    status, cab, _ = banco.pedir("GET", ruta_authorize("basura.basura", challenge))
    assert status == 400 and "Location" not in cab
    status, cab, _ = banco.pedir("GET", "/authorize")
    assert status == 400 and "Location" not in cab


def test_authorize_sin_pkce_redirige_con_error(banco):
    cliente = registrar(banco)
    status, cab, _ = banco.pedir("GET", ruta_authorize(cliente["client_id"], None, code_challenge_method=None))
    assert status == 302
    p = codigo_de(cab)
    assert p["error"] == ["invalid_request"] and p["state"] == ["estado-cliente-42"]
    status, cab, _ = banco.pedir("GET", ruta_authorize(cliente["client_id"], pkce()[1], code_challenge_method="plain"))
    assert status == 302 and codigo_de(cab)["error"] == ["invalid_request"]


def test_authorize_response_type_malo(banco):
    cliente = registrar(banco)
    status, cab, _ = banco.pedir("GET", ruta_authorize(cliente["client_id"], pkce()[1], response_type="token"))
    assert status == 302 and codigo_de(cab)["error"] == ["unsupported_response_type"]


def test_formulario_cabeceras_y_escape(banco):
    cliente = registrar(banco, client_name='<b>"Malo"</b>')
    status, cab, cuerpo = banco.pedir("GET", ruta_authorize(cliente["client_id"], pkce()[1]))
    assert status == 200
    assert cab["Cache-Control"] == "no-store"
    assert cab["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in cab["Content-Security-Policy"]
    pagina = cuerpo.decode("utf-8")
    assert "<b>" not in pagina and "&lt;b&gt;&quot;Malo&quot;&lt;/b&gt;" in pagina


def test_csrf(banco):
    cliente = registrar(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    # Sin el campo firmado
    status, cab, _ = banco.pedir("POST", "/authorize", {"usuario": "uxiop", "password": CLAVE})
    assert status == 400 and "Location" not in cab
    # Manipulado
    cuerpo, firma = peticion.split(".")
    otro = ("A" if cuerpo[5] != "A" else "B")
    status, cab, _ = login(banco, cuerpo[:5] + otro + cuerpo[6:] + "." + firma)
    assert status == 400 and "Location" not in cab
    status, cab, _ = login(banco, peticion + "x")
    assert status == 400 and "Location" not in cab
    # Caducado (firmado bien, pero de hace más de 1800 s)
    datos = json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)))
    datos["exp"] = time.time() - 1
    status, cab, _ = login(banco, srv._firmar_peticion(banco.config.secreto, datos))
    assert status == 400 and "Location" not in cab
    # Firmado con otro secreto
    status, cab, _ = login(banco, srv._firmar_peticion(b"otro" * 8, json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)))))
    assert status == 400 and "Location" not in cab
    # Ningún intento llegó a Grafana
    assert banco.grafana.validaciones == []


def test_campo_firmado_caduca_en_1800s(banco):
    cliente = registrar(banco)
    antes = time.time()
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    cuerpo = peticion.split(".")[0]
    datos = json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)))
    assert antes + 1800 <= datos["exp"] <= time.time() + 1800


def test_password_mala_generica(banco):
    cliente = registrar(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    status, cab, cuerpo = login(banco, peticion, password="mala")
    assert status == 200 and "Location" not in cab
    pagina = cuerpo.decode("utf-8")
    assert html.escape(MENSAJE_GENERICO) in pagina
    status, _, cuerpo = login(banco, peticion, usuario="no-existe")
    assert cuerpo.decode("utf-8") == pagina.replace('value="uxiop"', 'value="no-existe"')


def test_bloqueo_por_login(banco):
    cliente = registrar(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    for i in range(5):
        # Mayúsculas y espacios cuentan como el mismo login
        status, _, cuerpo = login(banco, peticion, usuario=" UXIOP " if i % 2 else "uxiop", password="mala")
        assert status == 200
    llamadas = len(banco.grafana.validaciones)
    status, cab, cuerpo = login(banco, peticion)
    assert status == 200 and "Location" not in cab
    assert html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
    # Bloqueado: ni se pregunta a Grafana
    assert len(banco.grafana.validaciones) == llamadas
    # El email es la misma cuenta: también bloqueado (el contador va por cuenta, no por lo escrito)
    status, cab, _ = login(banco, peticion, usuario="uxio@edisa.com")
    assert status == 200 and "Location" not in cab
    assert len(banco.grafana.validaciones) == llamadas


def test_dos_puntos_en_usuario(banco):
    # 'uxiop:clave-Buena' + '-1234' haría que Grafana probase la clave 'clave-Buena-1234' de uxiop
    cliente = registrar(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    prefijo, resto = CLAVE[:5], CLAVE[5:]
    status, cab, cuerpo = login(banco, peticion, usuario="uxiop:" + prefijo, password=resto)
    assert status == 200 and "Location" not in cab
    assert html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
    assert banco.grafana.validaciones == []


class GrafanaLento(GrafanaFalso):
    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def validar_password(self, usuario, password):
        with self._lock:
            self.validaciones.append(usuario)
        time.sleep(0.3)
        return None


def test_bloqueo_con_peticiones_en_paralelo():
    b = Banco(config(), GrafanaLento())
    try:
        cliente = registrar(b)
        peticion = formulario(b, cliente["client_id"], pkce()[1])
        estados = []
        hilos = [threading.Thread(target=lambda: estados.append(login(b, peticion, password="mala")[0])) for _ in range(12)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(20)
        # Exactamente 5 llegan a Grafana (el cupo) y fallan con 200; los que se quedan fuera mientras
        # esos siguen en curso reciben 503 (reintentar) y los que llegan con el bloqueo ya puesto, 200
        assert len(estados) == 12 and set(estados) <= {200, 503}
        assert len(b.grafana.validaciones) == 5
        # Y queda bloqueado: el siguiente no suma ninguna validación y recibe el mensaje genérico
        status, _, cuerpo = login(b, peticion, password="mala")
        assert status == 200 and html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
        assert len(b.grafana.validaciones) == 5
    finally:
        b.parar()


def test_acierto_con_ip_no_gasta_cupo_de_la_ip():
    b = Banco(config(ip_confiable=True), GrafanaFalso())
    try:
        cliente = registrar(b)
        peticion = formulario(b, cliente["client_id"], pkce()[1])
        for _ in range(8):
            assert login(b, peticion, cabeceras={"X-Real-IP": "203.0.113.7"})[0] == 302
    finally:
        b.parar()


def test_bloqueo_por_ip_con_proxy_confiable():
    b = Banco(config(ip_confiable=True), GrafanaFalso())
    try:
        cliente = registrar(b)
        peticion = formulario(b, cliente["client_id"], pkce()[1])
        for i in range(5):
            login(b, peticion, usuario=f"usuario{i}", password="mala", cabeceras={"X-Real-IP": "203.0.113.7"})
        status, _, cuerpo = login(b, peticion, cabeceras={"X-Real-IP": "203.0.113.7"})
        assert status == 200 and html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
        assert login(b, peticion, cabeceras={"X-Real-IP": "198.51.100.9"})[0] == 302
    finally:
        b.parar()


def test_x_real_ip_ignorada_sin_proxy_confiable(banco):
    cliente = registrar(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    for i in range(5):
        login(banco, peticion, usuario=f"usuario{i}", password="mala", cabeceras={"X-Real-IP": "203.0.113.7"})
    assert login(banco, peticion, cabeceras={"X-Real-IP": "203.0.113.7"})[0] == 302


def test_email_como_usuario(banco):
    cliente, tokens, _, _ = flujo(banco, usuario="uxio@edisa.com")
    status, cab, _ = verificar(banco, tokens["access_token"])
    assert status == 200 and cab["X-Pulse-Usuario"] == "uxiop"


def test_login_no_ascii_rechazado(banco):
    banco.grafana.validar_password = lambda u, p: UsuarioGrafana("josé", 9)
    cliente = registrar(banco)
    status, cab, _ = login(banco, formulario(banco, cliente["client_id"], pkce()[1]))
    assert status == 200 and "Location" not in cab


# --- /token ----------------------------------------------------------------------------


def test_token_grant_desconocido(banco):
    status, cab, cuerpo = banco.pedir("POST", "/token", {"grant_type": "password"})
    assert status == 400 and json.loads(cuerpo)["error"] == "unsupported_grant_type"
    assert cab["Cache-Control"] == "no-store"


def test_token_cliente_confidencial(banco):
    cliente = registrar(banco, token_endpoint_auth_method="client_secret_basic")
    verifier, challenge = pkce()
    _, cab, _ = login(banco, formulario(banco, cliente["client_id"], challenge))
    code = codigo_de(cab)["code"][0]
    # Sin secreto: 401 con WWW-Authenticate Basic
    status, cab, error = canjear(banco, cliente["client_id"], code, verifier)
    assert status == 401 and error["error"] == "invalid_client"
    assert cab["WWW-Authenticate"].startswith("Basic")
    assert cab["Cache-Control"] == "no-store"
    # Con secreto por Basic
    _, cab, _ = login(banco, formulario(banco, cliente["client_id"], challenge))
    code = codigo_de(cab)["code"][0]
    basic = base64.b64encode(f"{cliente['client_id']}:{cliente['client_secret']}".encode()).decode()
    status, _, cuerpo = banco.pedir("POST", "/token", {"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT},
                                    {"Authorization": "Basic " + basic})
    assert status == 200, cuerpo


def test_token_parametro_repetido(banco):
    status, _, cuerpo = banco.pedir("POST", "/token", "grant_type=refresh_token&grant_type=refresh_token")
    assert status == 400 and json.loads(cuerpo)["error"] == "invalid_request"


def test_cuerpo_demasiado_grande(banco):
    status, _, _ = banco.pedir("POST", "/token", "x=" + "a" * 70000)
    assert status == 413


# --- /oauth/verificar ------------------------------------------------------------------


def test_usuario_borrado(banco):
    cliente, tokens, _, _ = flujo(banco)
    del banco.grafana.activos["uxiop"]
    status, cab, cuerpo = verificar(banco, tokens["access_token"])
    assert status == 401 and cuerpo == b"" and "X-Pulse-Usuario" not in cab
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"


def test_usuario_recreado_con_otro_id(banco):
    # Borrado y vuelto a crear con el mismo login (p. ej. por el auth proxy de Grafana con
    # auto_sign_up): es otro usuario y los tokens del anterior no valen
    cliente, tokens, _, _ = flujo(banco)
    banco.grafana.activos["uxiop"] = 8
    status, cab, cuerpo = verificar(banco, tokens["access_token"])
    assert status == 401 and cuerpo == b"" and "X-Pulse-Usuario" not in cab
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"
    # Con su id original los mismos tokens siguen valiendo (p. ej. tras reactivarlo)
    banco.grafana.activos["uxiop"] = 7
    assert verificar(banco, tokens["access_token"])[0] == 200


def test_renovacion_conserva_uid(banco):
    cliente, tokens, _, _ = flujo(banco)
    _, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    for clave in ("access_token", "refresh_token"):
        tipo = "acceso" if clave == "access_token" else "renovacion"
        datos = srv.verificar(banco.config.secreto, nuevos[clave], tipo)
        assert datos["uid"] == 7 and datos["sub"] == "uxiop"


@pytest.mark.parametrize("uid", [None, "7", True, 7.0])
def test_token_sin_uid_valido_rechazado(banco, uid):
    # Tokens sin uid (o con uno que no es un entero) no valen ni para /mcp ni para renovar
    cliente = registrar(banco)
    secreto = banco.config.secreto
    acceso = emitir(secreto, "uxiop", "acceso", cliente["client_id"], 3600, uid=uid)
    renovacion = emitir(secreto, "uxiop", "renovacion", cliente["client_id"], 3600, uid=uid)
    status, cab, _ = verificar(banco, acceso)
    assert status == 401 and "X-Pulse-Usuario" not in cab
    status, _, error = renovar(banco, cliente["client_id"], renovacion)
    assert status == 400 and error["error"] == "invalid_grant"


@pytest.mark.parametrize("autorizacion", [
    None, "", "Bearer", "Bearer ", "Basic dXhpb3A6eA==", "Bearer basura", "Bearer a.b.c", "Bearer ....",
    "Bearer " + "x" * 5000, "Bearer éé.é",
])
def test_verificar_basura_401(banco, autorizacion):
    cabeceras = {} if autorizacion is None else {"Authorization": autorizacion.encode("utf-8").decode("latin-1")}
    status, cab, cuerpo = banco.pedir("GET", "/oauth/verificar", cabeceras=cabeceras)
    assert status == 401 and cuerpo == b"" and "X-Pulse-Usuario" not in cab


def test_verificar_bearer_insensible_a_mayusculas(banco):
    _, tokens, _, _ = flujo(banco)
    status, _, _ = banco.pedir("GET", "/oauth/verificar", cabeceras={"Authorization": "bearer " + tokens["access_token"]})
    assert status == 200


# --- Grafana caído ---------------------------------------------------------------------
# Grafana que no responde no es un usuario que ya no existe: nada de 401 ni invalid_grant,
# que harían al cliente tirar sus tokens y repetir el login.


def test_verificar_grafana_caido_503(banco):
    _, tokens, _, _ = flujo(banco)
    banco.grafana.caido = True
    status, cab, cuerpo = verificar(banco, tokens["access_token"])
    assert status == 503 and cuerpo == b"" and "X-Pulse-Usuario" not in cab
    # Con Grafana de vuelta, el mismo token vale
    banco.grafana.caido = False
    status, cab, _ = verificar(banco, tokens["access_token"])
    assert status == 200 and cab["X-Pulse-Usuario"] == "uxiop"


def test_verificar_otro_error_inesperado_sigue_401(banco):
    # Solo GrafanaNoDisponible da 503; cualquier otra excepción sigue dando 401 (nunca un 500 hacia nginx)
    _, tokens, _, _ = flujo(banco)

    def roto(login, uid):
        raise RuntimeError("fallo inesperado")

    banco.grafana.estado_usuario = roto
    status, cab, cuerpo = verificar(banco, tokens["access_token"])
    assert status == 401 and cuerpo == b"" and "X-Pulse-Usuario" not in cab


def test_renovacion_grafana_caido_503_sin_gastar_el_token(banco):
    cliente, tokens, _, _ = flujo(banco)
    banco.grafana.caido = True
    status, cab, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 503 and error["error"] == "temporarily_unavailable", error
    assert error["error_description"]
    assert "access_token" not in error and "refresh_token" not in error
    assert cab["Retry-After"] == "30"
    assert cab["Cache-Control"] == "no-store" and cab["Pragma"] == "no-cache"
    # Con Grafana de vuelta, el MISMO token de renovación funciona: no se gastó
    banco.grafana.caido = False
    status, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 200, nuevos
    assert verificar(banco, nuevos["access_token"])[0] == 200
    # Y la rotación sigue igual: una vez usado, ya no vale
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"


@pytest.mark.parametrize("ip_confiable", [False, True])
def test_login_grafana_caido_503_sin_contar_como_fallo(ip_confiable):
    b = Banco(config(ip_confiable=ip_confiable), GrafanaFalso())
    try:
        cliente = registrar(b)
        peticion = formulario(b, cliente["client_id"], pkce()[1])
        ip = {"X-Real-IP": "203.0.113.7"}
        b.grafana.caido = True
        # Más intentos seguidos que el máximo de fallos (5), con la contraseña buena y con una mala
        for i in range(6):
            status, cab, cuerpo = login(b, peticion, password=CLAVE if i % 2 else "mala", cabeceras=ip)
            pagina = cuerpo.decode("utf-8")
            assert status == 503 and "Location" not in cab
            assert cab["Retry-After"] == "30"
            assert cab["Cache-Control"] == "no-store" and cab["X-Frame-Options"] == "DENY"
            assert html.escape(srv.MENSAJE_GRAFANA_NO_DISPONIBLE) in pagina
            assert html.escape(MENSAJE_GENERICO) not in pagina
            # El mismo campo firmado y el usuario escrito: puede reintentar sin volver a empezar
            assert campo_peticion(pagina) == peticion
            assert 'value="uxiop"' in pagina
        assert len(b.grafana.validaciones) == 6  # ninguno se quedó en el bloqueo
        # Grafana de vuelta: la contraseña buena entra (ni el login ni la IP quedaron bloqueados)
        b.grafana.caido = False
        status, cab, _ = login(b, peticion, cabeceras=ip)
        assert status == 302 and codigo_de(cab)["code"]
    finally:
        b.parar()


@pytest.mark.parametrize("ip_confiable", [False, True])
def test_login_con_intentos_en_curso_503_sin_dar_la_clave_por_mala(ip_confiable):
    # Grafana colgado: cada intento retiene su reserva hasta 5 s (timeout). Si el cupo (5) lo llenan
    # intentos aún en curso y no hay bloqueo de verdad, no se culpa a la contraseña: 503 y reintentar
    b = Banco(config(ip_confiable=ip_confiable), GrafanaFalso())
    try:
        cliente = registrar(b)
        peticion = formulario(b, cliente["client_id"], pkce()[1])
        ip = {"X-Real-IP": "203.0.113.7"}
        # Cinco intentos esperando a Grafana: de la misma cuenta (uxiop, id 7) o, con proxy
        # confiable, de la misma IP
        clave = "ip:203.0.113.7" if ip_confiable else "cuenta:7"
        bloqueos = b._servidor.bloqueos
        for _ in range(5):
            assert bloqueos.intentar(clave)
        # Cinco intentos más mientras esos siguen en curso: 503 cada uno y ninguno cuenta como fallo
        # (si contaran, al quinto la clave quedaría bloqueada y la contraseña buena ya no entraría)
        for _ in range(5):
            status, cab, cuerpo = login(b, peticion, cabeceras=ip)
            pagina = cuerpo.decode("utf-8")
            assert status == 503 and "Location" not in cab
            assert cab["Retry-After"] == srv.REINTENTAR_EN_CURSO["Retry-After"]
            assert html.escape(srv.MENSAJE_INTENTOS_EN_CURSO) in pagina
            assert html.escape(MENSAJE_GENERICO) not in pagina
            assert campo_peticion(pagina) == peticion
        assert b.grafana.validaciones == []  # ni se preguntó a Grafana
        assert not bloqueos.bloqueado(clave)
        # Los intentos en curso acaban sin fallo (Grafana caído): la contraseña buena entra
        for _ in range(5):
            bloqueos.liberar(clave)
        status, cab, _ = login(b, peticion, cabeceras=ip)
        assert status == 302 and codigo_de(cab)["code"]
    finally:
        b.parar()


def test_mensaje_grafana_no_disponible():
    assert srv.MENSAJE_GRAFANA_NO_DISPONIBLE == (
        "Pulse no puede comprobar tu usuario ahora mismo. Inténtalo de nuevo en unos minutos."
    )


def test_log_grafana_caido_sin_secretos(banco, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    cliente, tokens, code, verifier = flujo(banco)
    peticion = formulario(banco, cliente["client_id"], pkce()[1])
    banco.grafana.caido = True
    assert login(banco, peticion, password="clave-durante-la-caida")[0] == 503
    assert renovar(banco, cliente["client_id"], tokens["refresh_token"])[0] == 503
    assert verificar(banco, tokens["access_token"])[0] == 503
    # Un aviso "Grafana no responde" en cada caso
    avisos = [r.getMessage() for r in caplog.records
              if r.levelno == logging.WARNING and r.getMessage().startswith("Grafana no responde")]
    assert len(avisos) == 3, avisos
    texto = caplog.text + "\n".join(str(r.args) for r in caplog.records)
    for secreto in ("clave-durante-la-caida", CLAVE, code, verifier, peticion, "estado-cliente-42",
                    tokens["access_token"], tokens["refresh_token"]):
        assert secreto not in texto
    salida = capsys.readouterr()
    assert salida.err == "" and salida.out == ""


# --- Rutas y log -----------------------------------------------------------------------


def test_rutas_raiz_sin_metadatos(banco):
    # Sin pedir antes ningún .well-known
    cliente = registrar(banco)
    status, _, _ = banco.pedir("GET", ruta_authorize(cliente["client_id"], pkce()[1]))
    assert status == 200
    status, _, cuerpo = banco.pedir("POST", "/token", {"grant_type": "authorization_code"})
    assert status == 400 and json.loads(cuerpo)["error"] == "invalid_request"


def test_log_sin_secretos(banco, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    cliente, tokens, code, verifier = flujo(banco)
    _, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    login(banco, formulario(banco, cliente["client_id"], pkce()[1]), password="otra-clave-mala")
    verificar(banco, tokens["access_token"])
    verificar(banco, "basura-que-no-vale")
    texto = caplog.text + "\n".join(str(r.args) for r in caplog.records)
    # Hay log: la línea de cada petición, sin su query, y el login correcto
    assert "GET /authorize 200" in texto
    assert "POST /token 200" in texto
    assert "uxiop" in texto
    for secreto in (CLAVE, "otra-clave-mala", code, verifier, "estado-cliente-42", tokens["access_token"],
                    tokens["refresh_token"], nuevos["access_token"], nuevos["refresh_token"], "basura-que-no-vale"):
        assert secreto not in texto
    # Nada suelto por stderr ni stdout (el log va por logging)
    salida = capsys.readouterr()
    assert salida.err == "" and salida.out == ""


@pytest.mark.parametrize("linea", [b"GET /authorize?code=SECRETO-1 HTTP/9.9", b"GET /authorize?code=SECRETO-1 HTTP/1.1 basura"])
def test_peticion_mal_formada(banco, caplog, linea):
    caplog.set_level(logging.DEBUG)
    with socket.create_connection(("127.0.0.1", banco.puerto), timeout=10) as s:
        s.sendall(linea + b"\r\n\r\n")
        respuesta = s.makefile("rb").read()
    # Con una versión no admitida http.server contesta al estilo HTTP/0.9: solo la página de error
    assert b"Error code: 400" in respuesta or b"Error code: 505" in respuesta
    assert "SECRETO-1" not in caplog.text
    assert "Error no controlado" not in caplog.text and "Traceback" not in caplog.text


# --- __main__ --------------------------------------------------------------------------


def test_main_sin_url_publica_sale_con_0(caplog):
    assert principal.main({}) == 0
    assert "PULSE_URL_PUBLICA" in caplog.text


@pytest.mark.parametrize("url", [URL + "/ruta", URL + "/ruta/", URL + "/a/b"])
def test_main_url_con_ruta_sale_con_0(caplog, tmp_path, url):
    # Como en entrypoint.sh: se trata como no definida (las rutas OAuth van en la raíz del host)
    entorno = {"PULSE_URL_PUBLICA": url, "GRAFANA_ADMIN_USER": "admin", "GRAFANA_ADMIN_PASSWORD": "x",
               "PULSE_SECRETO_OAUTH": "e" * 32}
    assert principal.main(entorno) == 0
    assert "PULSE_URL_PUBLICA con ruta" in caplog.text
    with pytest.raises(principal.ErrorConfig):
        principal.leer_config(entorno, str(tmp_path / "no-existe"))


def test_main_url_normalizada_como_entrypoint(tmp_path):
    entorno = {"PULSE_URL_PUBLICA": "  " + URL + "//\n", "PULSE_SECRETO_OAUTH": "e" * 32}
    assert principal.leer_config(entorno, str(tmp_path / "no-existe")).url_publica == URL


def test_main_config_desde_entorno(tmp_path):
    fichero = tmp_path / "secreto"
    fichero.write_bytes(b"f" * 40 + b"\n")
    entorno = {
        "PULSE_URL_PUBLICA": URL + "/",
        "PULSE_OAUTH_REDIRECCIONES": "https://a.example/cb, https://b.example/x/*",
        "PULSE_PROXY_CONFIABLE": "10.0.0.0/8",
        "GRAFANA_ADMIN_USER": "admin",
        "GRAFANA_ADMIN_PASSWORD": "x",
    }
    c = principal.leer_config(entorno, str(fichero))
    assert c.url_publica == URL
    assert c.secreto == b"f" * 40
    assert c.redirecciones_extra == ("https://a.example/cb", "https://b.example/x/*")
    assert c.ip_confiable is True
    c = principal.leer_config(dict(entorno, PULSE_SECRETO_OAUTH="e" * 32, PULSE_PROXY_CONFIABLE=""), str(fichero))
    assert c.secreto == b"e" * 32 and c.ip_confiable is False


def test_main_secreto_corto_o_ausente(tmp_path):
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": "admin", "GRAFANA_ADMIN_PASSWORD": "x"}
    with pytest.raises(principal.ErrorConfig):
        principal.leer_config(entorno, str(tmp_path / "no-existe"))
    with pytest.raises(principal.ErrorConfig):
        principal.leer_config(dict(entorno, PULSE_SECRETO_OAUTH="corto"), str(tmp_path / "no-existe"))


class ServidorFalso:
    server_address = ("127.0.0.1", 8687)

    def serve_forever(self):
        pass

    def server_close(self):
        pass


def test_main_basta_el_usuario_admin_sin_contrasena(monkeypatch):
    # La consulta de usuarios va como el admin por el auth proxy de Grafana: pulse-oauth ya no
    # necesita GRAFANA_ADMIN_PASSWORD, solo GRAFANA_ADMIN_USER
    creados = []
    monkeypatch.setattr(principal, "crear_servidor", lambda config, grafana: creados.append(grafana) or ServidorFalso())
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": "admin", "PULSE_SECRETO_OAUTH": "e" * 32,
               "PULSE_SECRETO_INTERNO": "s3cr3t0"}
    assert principal.main(entorno) == 0
    assert len(creados) == 1


def test_main_pregunta_por_la_entrada_interna_con_su_secreto(monkeypatch):
    # Grafana solo acepta el auth proxy desde nginx: pulse-oauth va por la entrada
    # interna (127.0.0.1:3001) con PULSE_SECRETO_INTERNO, nunca directo a :3000 (#68)
    creados = []
    monkeypatch.setattr(principal, "crear_servidor", lambda config, grafana: creados.append(grafana) or ServidorFalso())
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": "admin", "PULSE_SECRETO_OAUTH": "e" * 32,
               "PULSE_SECRETO_INTERNO": "s3cr3t0"}
    assert principal.main(entorno) == 0
    assert principal.URL_GRAFANA == "http://127.0.0.1:3001"
    assert creados[0]._interna == {"X-Pulse-Interno": "s3cr3t0"}


def test_main_sin_secreto_interno_no_arranca(monkeypatch, caplog):
    monkeypatch.setattr(principal, "crear_servidor", lambda *a: pytest.fail("no debe arrancar"))
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": "admin", "PULSE_SECRETO_OAUTH": "e" * 32}
    assert principal.main(entorno) == 1
    assert "PULSE_SECRETO_INTERNO" in caplog.text


@pytest.mark.parametrize("usuario", ["", "admin\r\nX-Otra: 1", " admin", "admin ", "administración"])
def test_main_usuario_admin_que_no_cabe_en_la_cabecera(monkeypatch, caplog, usuario):
    # GRAFANA_ADMIN_USER va en la cabecera del auth proxy: si no cabe en ella, no arranca y lo dice
    monkeypatch.setattr(principal, "crear_servidor", lambda *a: pytest.fail("no debe arrancar"))
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": usuario, "GRAFANA_ADMIN_PASSWORD": "x",
               "PULSE_SECRETO_OAUTH": "e" * 32}
    assert principal.main(entorno) == 1
    assert "GRAFANA_ADMIN_USER" in caplog.text and "cabecera" in caplog.text


# --- Caducidad absoluta, revocación y cambio de contraseña ------------------------------


def _token_sin_aut(secreto, tipo, client_id, segundos=3600):
    """Token con el formato anterior (sin 'aut' ni 'iat'), firmado como los de verdad."""
    datos = {"sub": "uxiop", "typ": tipo, "cid": client_id, "exp": time.time() + segundos, "jti": secrets.token_hex(16), "uid": 7}
    payload = _b64url(json.dumps(datos, separators=(",", ":")).encode("utf-8"))
    return payload + "." + _b64url(_firmar(secreto, payload))


def test_token_sin_aut_rechazado(banco):
    # Tokens anteriores a la caducidad absoluta: hay que repetir el login
    cliente = registrar(banco)
    secreto = banco.config.secreto
    status, cab, _ = verificar(banco, _token_sin_aut(secreto, "acceso", cliente["client_id"]))
    assert status == 401 and "X-Pulse-Usuario" not in cab
    status, _, error = renovar(banco, cliente["client_id"], _token_sin_aut(secreto, "renovacion", cliente["client_id"]))
    assert status == 400 and error["error"] == "invalid_grant"


def test_renovacion_conserva_aut(banco):
    cliente, tokens, _, _ = flujo(banco)
    aut = srv.verificar(banco.config.secreto, tokens["refresh_token"], "renovacion")["aut"]
    _, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    for clave, tipo in (("access_token", "acceso"), ("refresh_token", "renovacion")):
        assert srv.verificar(banco.config.secreto, nuevos[clave], tipo)["aut"] == aut


def test_renovacion_no_pasa_de_90_dias(banco):
    # Cerca del tope, el nuevo token de renovación (y el de acceso) caduca en el tope, no 30 días después
    cliente = registrar(banco)
    ahora = time.time()
    aut = ahora - SEGUNDOS_SESION_MAXIMA + 600  # quedan 10 minutos
    refresh = emitir(banco.config.secreto, "uxiop", "renovacion", cliente["client_id"], 3600, uid=7, aut=aut)
    status, _, nuevos = renovar(banco, cliente["client_id"], refresh)
    assert status == 200, nuevos
    assert nuevos["expires_in"] <= 600
    datos = srv.verificar(banco.config.secreto, nuevos["refresh_token"], "renovacion")
    assert datos["exp"] <= aut + SEGUNDOS_SESION_MAXIMA + 1
    assert srv.verificar(banco.config.secreto, nuevos["access_token"], "acceso")["exp"] <= aut + SEGUNDOS_SESION_MAXIMA + 1


def test_renovacion_pasados_90_dias_rechazada(banco):
    cliente = registrar(banco)
    aut = time.time() - SEGUNDOS_SESION_MAXIMA - 1
    refresh = emitir(banco.config.secreto, "uxiop", "renovacion", cliente["client_id"], 3600, uid=7, aut=aut)
    status, _, error = renovar(banco, cliente["client_id"], refresh)
    assert status == 400 and error["error"] == "invalid_grant" and "90" in error["error_description"]


def test_renovacion_gastada_sigue_gastada_tras_reinicio(banco):
    cliente, tokens, _, _ = flujo(banco)
    assert renovar(banco, cliente["client_id"], tokens["refresh_token"])[0] == 200
    banco.parar()
    banco.arrancar()
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"


def test_cambio_de_contrasena_corta_los_tokens(banco):
    cliente, tokens, _, _ = flujo(banco)
    # Grafana mueve updatedAt al cambiar la contraseña
    banco.grafana.actualizados["uxiop"] = time.time() + 1
    status, cab, _ = verificar(banco, tokens["access_token"])
    assert status == 401 and "X-Pulse-Usuario" not in cab
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"
    # Queda guardado: aunque Grafana dejara de dar updatedAt, los tokens viejos siguen sin valer
    assert banco.estado.no_valido_antes("uxiop") == banco.grafana.actualizados["uxiop"]
    banco.grafana.actualizados.clear()
    assert verificar(banco, tokens["access_token"])[0] == 401


def test_tokens_posteriores_al_cambio_valen(banco):
    banco.grafana.actualizados["uxiop"] = time.time() - 5
    cliente, tokens, _, _ = flujo(banco)
    assert verificar(banco, tokens["access_token"])[0] == 200
    assert renovar(banco, cliente["client_id"], tokens["refresh_token"])[0] == 200


def test_renovar_dentro_de_la_cache_no_escapa_al_cambio(banco):
    # Un token renovado después del cambio sigue siendo de la sesión anterior (mismo aut): no vale
    cliente, tokens, _, _ = flujo(banco)
    _, _, nuevos = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    banco.grafana.actualizados["uxiop"] = time.time() + 1
    assert verificar(banco, nuevos["access_token"])[0] == 401
    assert renovar(banco, cliente["client_id"], nuevos["refresh_token"])[1] is not None


@pytest.mark.parametrize("objetivo", ["uxiop", "UXIOP", TODOS])
def test_revocar_corta_los_tokens(banco, objetivo):
    cliente, tokens, _, _ = flujo(banco)
    time.sleep(0.02)
    banco.estado.invalidar(objetivo)
    assert verificar(banco, tokens["access_token"])[0] == 401
    status, _, error = renovar(banco, cliente["client_id"], tokens["refresh_token"])
    assert status == 400 and error["error"] == "invalid_grant"
    # Un login nuevo vuelve a funcionar
    time.sleep(0.02)
    _, nuevos, _, _ = flujo(banco)
    assert verificar(banco, nuevos["access_token"])[0] == 200


def test_revocar_sobrevive_al_reinicio(banco):
    _, tokens, _, _ = flujo(banco)
    time.sleep(0.02)
    banco.estado.invalidar("uxiop")
    banco.parar()
    banco.arrancar()
    assert verificar(banco, tokens["access_token"])[0] == 401


def test_revocar_por_linea_de_ordenes_corta_al_servidor(banco, capsys):
    _, tokens, _, _ = flujo(banco)
    time.sleep(0.02)
    assert principal.revocar(["uxiop"], banco.fichero_estado) == 0
    assert verificar(banco, tokens["access_token"])[0] == 401


def test_main_sin_poder_abrir_el_estado_no_arranca(monkeypatch, caplog):
    def falla(config, grafana):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(principal, "crear_servidor", falla)
    entorno = {"PULSE_URL_PUBLICA": URL, "GRAFANA_ADMIN_USER": "admin", "PULSE_SECRETO_OAUTH": "e" * 32,
               "PULSE_SECRETO_INTERNO": "s3cr3t0"}
    assert principal.main(entorno) == 1
    assert "estado.db" in caplog.text
