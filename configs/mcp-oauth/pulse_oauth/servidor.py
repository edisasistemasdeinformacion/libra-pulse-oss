# Servidor de autorización OAuth 2.1 de pulse-oauth (ThreadingHTTPServer, solo biblioteca estándar).
# Escucha en 127.0.0.1 detrás de nginx: metadatos (RFC 8414 / RFC 9728), registro dinámico,
# login con usuarios de Grafana, /token (authorization_code con PKCE S256 y refresh_token) y
# /oauth/verificar para el auth_request de nginx.
# Nunca se registran contraseñas, códigos, tokens, la query de la petición ni cabeceras Authorization.
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlencode, urlsplit

from .bloqueos import Bloqueos
from .estado import EstadoTokens
from .clientes import (
    METODOS_AUTH, cliente_autenticado, credenciales_cliente, leer_cliente, redireccion_permitida, registrar,
)
from .grafana import EstadoUsuario, Grafana, GrafanaNoDisponible, _es_id
from .tokens import (
    SEGUNDOS_ACCESO, SEGUNDOS_CODIGO, _b64url, _b64url_dec, emitir, pkce_valido, segundos_renovacion, verificar,
)

_log = logging.getLogger(__name__)

RUTA_MCP = "/mcp"
RUTA_META_RECURSO = "/.well-known/oauth-protected-resource"
RUTA_META_SERVIDOR = "/.well-known/oauth-authorization-server"
RUTA_AUTHORIZE = "/authorize"
RUTA_TOKEN = "/token"
RUTA_REGISTER = "/register"
RUTA_VERIFICAR = "/oauth/verificar"
CABECERA_USUARIO = "X-Pulse-Usuario"

SEGUNDOS_FORMULARIO = 1800  # vigencia del campo firmado del formulario de login
MAX_CUERPO = 64 * 1024  # bytes; ninguna petición legítima se acerca
MAX_DESCARTE = 1024 * 1024  # lo que se llega a leer y tirar de un cuerpo demasiado grande antes de responder 413
MAX_STATE = 2048
MAX_USUARIO = 256
MAX_PASSWORD = 1024

MENSAJE_LOGIN_FALLIDO = (
    "Usuario o contraseña incorrectos. Si has fallado varias veces, espera unos minutos antes de volver a intentarlo."
)
MENSAJE_FALTAN_DATOS = "Escribe tu usuario y tu contraseña de Pulse."
MENSAJE_LOGIN_NO_ADMITIDO = (
    "Tu usuario de Pulse tiene caracteres que el MCP no admite. Pide al administrador de Pulse un usuario "
    "solo con letras sin acentos, números y signos básicos."
)
MENSAJE_PETICION_CADUCADA = (
    "La solicitud de acceso no es válida o ha caducado. Vuelve a conectar desde tu asistente de IA."
)
MENSAJE_GRAFANA_NO_DISPONIBLE = "Pulse no puede comprobar tu usuario ahora mismo. Inténtalo de nuevo en unos minutos."
MENSAJE_RENOVACION_NO_DISPONIBLE = (
    "Pulse no puede comprobar el usuario ahora mismo. Vuelve a intentarlo en unos minutos con el mismo token "
    "de renovación."
)

SIN_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
# Grafana no responde: se pide reintentar a los 30 s, lo mismo que responde nginx en /mcp
REINTENTAR = {"Retry-After": "30"}
# Cupos globales de fallos de login por minuto. Sin PULSE_PROXY_CONFIABLE no hay bloqueo por IP
# (todo llega con la IP de nginx): sin ellos se podrían probar contraseñas contra todos los usuarios,
# 5 por usuario cada 15 minutos. Son tres, para que nadie sin cuenta pueda dejar a los demás sin entrar:
# - existentes: fallos con cuentas de Grafana que existen (sin el admin). Lleno, durante un minuto no
#   entra ningún usuario (429), salvo el admin. Para llenarlo hay que conocer logins de verdad.
# - inexistentes: fallos con usuarios que no existen. Lleno, solo se rechazan esos (con el mismo
#   mensaje de usuario o contraseña incorrectos, sin preguntar a Grafana): no frena a nadie con cuenta.
# - admin: los del GRAFANA_ADMIN_USER, que no tiene bloqueo por cuenta (ver Config.admin). Los fallos
#   de otros usuarios no le cuentan; solo quien pruebe contra el propio admin le puede frenar, y como
#   mucho un minuto cada vez.
MAX_FALLOS_GLOBAL = 20
MAX_FALLOS_INEXISTENTES = 20
MAX_FALLOS_ADMIN = 10
SEGUNDOS_CUPO_GLOBAL = 60
CLAVE_GLOBAL = "global"
REINTENTAR_CUPO = {"Retry-After": str(SEGUNDOS_CUPO_GLOBAL)}
MENSAJE_CUPO_GLOBAL = (
    "Pulse ha recibido demasiados intentos de login fallidos. Espera un minuto y vuelve a intentarlo."
)
# El cupo o el contador de la cuenta los llenan intentos que aún no han acabado (no fallos): la
# contraseña no se ha comprobado y no se da por mala
REINTENTAR_EN_CURSO = {"Retry-After": "5"}
MENSAJE_INTENTOS_EN_CURSO = (
    "Pulse está comprobando otros intentos de login en este momento. Espera unos segundos y vuelve a intentarlo."
)
CABECERAS_FORMULARIO = {
    **SIN_CACHE,
    "X-Frame-Options": "DENY",
    # Sin form-action: tras el POST se redirige al cliente (otro origen) y algunos navegadores lo bloquearían
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # SHA-256 en base64url sin relleno (RFC 7636 4.2)
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")  # RFC 7636 4.1
# Login que se puede pasar tal cual en una cabecera HTTP a nginx y de ahí a Grafana:
# ASCII imprimible, sin espacios al principio ni al final
_LOGIN_VALIDO = re.compile(r"[!-~](?:[ -~]{0,254}[!-~])?")

_PLANTILLA = Template(Path(__file__).with_name("formulario.html").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Config:
    url_publica: str
    secreto: bytes
    redirecciones_extra: tuple[str, ...]
    ip_confiable: bool
    # GRAFANA_ADMIN_USER: sin bloqueo por usuario. Cualquiera podría dejarlo bloqueado una y otra vez
    # (5 contraseñas malas cada 15 minutos); le protegen su cupo global propio y, con proxy, el de la IP.
    admin: str = ""


# --- Campo firmado del formulario (anti-CSRF y sin estado entre GET y POST) ------------------


def _firma_peticion(secreto: bytes, cuerpo: str) -> str:
    # Prefijo propio: una firma de formulario nunca vale como client_id ni como token
    return _b64url(hmac.new(secreto, b"formulario:" + cuerpo.encode("ascii"), hashlib.sha256).digest())


def _firmar_peticion(secreto: bytes, datos: dict) -> str:
    """Parámetros de /authorize firmados: 'b64url(json).b64url(hmac)'."""
    cuerpo = _b64url(json.dumps(datos, separators=(",", ":")).encode("utf-8"))
    return cuerpo + "." + _firma_peticion(secreto, cuerpo)


def _leer_peticion(secreto: bytes, texto: str | None, ahora: float | None = None) -> dict | None:
    """Parámetros de /authorize si la firma vale y no ha caducado; None si no. Nunca lanza."""
    ahora = time.time() if ahora is None else ahora
    try:
        if not texto or texto.count(".") != 1:
            return None
        cuerpo, firma = texto.split(".")
        if not hmac.compare_digest(firma.encode("ascii"), _firma_peticion(secreto, cuerpo).encode("ascii")):
            return None
        datos = json.loads(_b64url_dec(cuerpo))
        if not isinstance(datos, dict) or float(datos["exp"]) <= ahora:
            return None
        if not all(isinstance(datos.get(k), str) for k in ("cid", "ru", "cc")):
            return None
        if datos.get("st") is not None and not isinstance(datos["st"], str):
            return None
        return datos
    except (ValueError, KeyError, TypeError, UnicodeError):
        return None


# --- Códigos de autorización -----------------------------------------------------------------


class Codigos:
    """Códigos de autorización en memoria: aleatorios, de un solo uso y con SEGUNDOS_CODIGO de vida.

    Un reinicio pierde los que estén a medio canjear (el usuario repite el login); los tokens no."""

    def __init__(self, segundos: int = SEGUNDOS_CODIGO):
        self._segundos = segundos
        self._codigos: dict[str, tuple[dict, float]] = {}
        self._lock = threading.Lock()

    def guardar(self, datos: dict, ahora: float | None = None) -> str:
        ahora = time.time() if ahora is None else ahora
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codigos = {k: v for k, v in self._codigos.items() if v[1] > ahora}
            self._codigos[code] = (datos, ahora + self._segundos)
        return code

    def canjear(self, code: str | None, ahora: float | None = None) -> dict | None:
        """Datos del código y lo borra (también si luego falla otra comprobación); None si no existe o caducó."""
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            emision = self._codigos.pop(code or "", None)
        if emision is None or emision[1] <= ahora:
            return None
        return emision[0]


# --- Servidor --------------------------------------------------------------------------------


class ServidorOAuth(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, direccion: tuple[str, int], config: Config, grafana: Grafana, estado: EstadoTokens):
        self.config = config
        self.grafana = grafana
        self.url = config.url_publica.rstrip("/")
        self.bloqueos = Bloqueos()
        self.cupo_global = Bloqueos(max_fallos=MAX_FALLOS_GLOBAL, ventana=SEGUNDOS_CUPO_GLOBAL,
                                    espera=SEGUNDOS_CUPO_GLOBAL)
        self.cupo_inexistentes = Bloqueos(max_fallos=MAX_FALLOS_INEXISTENTES, ventana=SEGUNDOS_CUPO_GLOBAL,
                                          espera=SEGUNDOS_CUPO_GLOBAL)
        self.cupo_admin = Bloqueos(max_fallos=MAX_FALLOS_ADMIN, ventana=SEGUNDOS_CUPO_GLOBAL,
                                   espera=SEGUNDOS_CUPO_GLOBAL)
        self.codigos = Codigos()
        # Renovaciones gastadas y «no válido antes de» por usuario, en /data: sobreviven a un reinicio
        self.estado = estado
        super().__init__(direccion, _Manejador)

    def sesion_revocada(self, login: str, aut: float, usuario: EstadoUsuario) -> bool:
        """True si la sesión OAuth (login con usuario y contraseña en `aut`) es anterior al «no válido
        antes de» del usuario: revocada con `python3 -m pulse_oauth revocar` o usuario modificado en
        Grafana después (cambio de contraseña, que mueve su updatedAt). Lo segundo se guarda también
        como «no válido antes de», para que no dependa de Grafana.

        Grafana no expone cuándo cambió la contraseña, solo updatedAt, que se mueve con cualquier cambio
        del usuario (perfil, ayudas vistas, sincronización del auth proxy): tras ellos el asistente pide
        el login otra vez. Documentado en wiki/06-consultas-ia.md."""
        if usuario.actualizado is not None and aut < usuario.actualizado:
            if self.estado.invalidar(login, usuario.actualizado):
                _log.info("Sesiones OAuth de %s anteriores a su último cambio en Grafana invalidadas", _limpio(login))
            return True
        return aut < self.estado.no_valido_antes(login)

    def handle_error(self, request, client_address) -> None:
        # Por defecto socketserver vuelca la traza a stderr; aquí va al log
        _log.exception("Error no controlado atendiendo una petición")


def crear_servidor(
    config: Config, grafana: Grafana, direccion: tuple[str, int] = ("127.0.0.1", 8687), estado: EstadoTokens | None = None,
) -> ThreadingHTTPServer:
    """Servidor OAuth. `estado`: por defecto, el de /data/pulse-oauth/estado.db."""
    return ServidorOAuth(direccion, config, grafana, estado if estado is not None else EstadoTokens())


def _instante_aut(datos: dict) -> float | None:
    """Claim 'aut' (instante del login) como número; None si falta o no vale."""
    aut = datos.get("aut")
    if isinstance(aut, bool) or not isinstance(aut, (int, float)):
        return None
    return float(aut)


def _limpio(texto: object, largo: int = 100) -> str:
    """Texto para el log: repr recortado (sin saltos de línea con los que falsear otras líneas)."""
    return repr(str(texto)[:largo])


def _campos(texto: str) -> dict[str, str] | None:
    """Parámetros de una query o formulario; None si están mal formados o alguno va repetido (RFC 6749 3.1)."""
    try:
        bruto = parse_qs(texto, keep_blank_values=True, errors="strict", max_num_fields=50)
    except ValueError:  # UnicodeDecodeError incluido
        return None
    if any(len(v) != 1 for v in bruto.values()):
        return None
    return {k: v[0] for k, v in bruto.items()}


def _con_parametros(uri: str, parametros: dict[str, str | None]) -> str:
    separador = "&" if urlsplit(uri).query else "?"
    return uri + separador + urlencode({k: v for k, v in parametros.items() if v is not None})


class _Manejador(BaseHTTPRequestHandler):
    server: ServidorOAuth
    server_version = "pulse-oauth"
    sys_version = ""
    timeout = 30  # un cliente lento no retiene un hilo indefinidamente

    # --- Log ----------------------------------------------------------------------------

    def _ruta(self) -> str:
        """Ruta de la petición sin la query (puede llevar code o state)."""
        return (getattr(self, "path", "") or "").split("?", 1)[0]

    def _ip_log(self) -> str:
        # Con la línea de petición mal formada aún no hay cabeceras
        cabeceras = getattr(self, "headers", None)
        return _limpio((cabeceras.get("X-Real-IP") if cabeceras else None) or self.client_address[0], 64)

    def _ip_bloqueo(self) -> str | None:
        """IP del cliente para los bloqueos: solo si hay proxy confiable (si no, todos llegan con la del proxy)."""
        if not self.server.config.ip_confiable:
            return None
        ip = (self.headers.get("X-Real-IP") or "").strip()
        return ip[:64] or None

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        ruta = self._ruta()
        if ruta == RUTA_VERIFICAR and str(code) == "200":
            return  # una por cada llamada al MCP: solo se registran los rechazos (más abajo)
        ruta = ruta[:200] if ruta.isprintable() else "<ruta no imprimible>"
        _log.info("%s %s %s", self.command, ruta, int(code) if str(code).isdigit() else code)

    def log_message(self, format: str, *args: object) -> None:
        # http.server lo usa para sus errores (send_error); los argumentos pueden llevar la línea de
        # petición entera, query incluida, así que no se registran
        codigo = args[0] if args and isinstance(args[0], int) else "?"
        _log.warning("Petición HTTP mal formada rechazada (%s) desde %s", codigo, self._ip_log())

    # --- Respuestas ---------------------------------------------------------------------

    def _responder(self, status: int, cuerpo: bytes = b"", tipo: str | None = None, cabeceras: dict[str, str] | None = None) -> None:
        self._respondido = True
        self.send_response(status)
        if tipo:
            self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        for nombre, valor in (cabeceras or {}).items():
            self.send_header(nombre, valor)
        self.end_headers()
        if cuerpo:
            self.wfile.write(cuerpo)

    def _json(self, status: int, datos: dict, cabeceras: dict[str, str] | None = None) -> None:
        self._responder(status, json.dumps(datos, ensure_ascii=False).encode("utf-8"), "application/json", cabeceras)

    def _texto(self, status: int, texto: str) -> None:
        self._responder(status, texto.encode("utf-8"), "text/plain; charset=utf-8", SIN_CACHE)

    def _redirigir(self, destino: str) -> None:
        self._responder(302, b"", None, {"Location": destino, **SIN_CACHE})

    def _error_token(self, codigo: str, descripcion: str, status: int = 400) -> None:
        _log.warning("POST /token rechazado desde %s: %s (%s)", self._ip_log(), codigo, descripcion)
        cabeceras = dict(SIN_CACHE)
        if status == 401:
            cabeceras["WWW-Authenticate"] = 'Basic realm="pulse-oauth"'  # RFC 6749 5.2
        self._json(status, {"error": codigo, "error_description": descripcion}, cabeceras)

    def _formulario(
        self, peticion: str, cliente: dict, redirect_uri: str, usuario: str = "", error: str = "",
        status: int = 200, cabeceras: dict[str, str] | None = None,
    ) -> None:
        e = html.escape
        pagina = _PLANTILLA.substitute(
            cliente=e(cliente.get("n") or "Una aplicación"),
            destino=e(urlsplit(redirect_uri).hostname or redirect_uri),
            peticion=e(peticion),
            usuario=e(usuario),
            error=f'<p class="error" role="alert">{e(error)}</p>' if error else "",
        )
        self._responder(status, pagina.encode("utf-8"), "text/html; charset=utf-8", {**CABECERAS_FORMULARIO, **(cabeceras or {})})

    # --- Entrada ------------------------------------------------------------------------

    def _leer_cuerpo(self) -> bytes | None:
        """Cuerpo de la petición; None si ya se respondió con un error (411, 400 o 413)."""
        if self.headers.get("Transfer-Encoding"):
            self._texto(411, "Content-Length obligatorio")
            return None
        try:
            largo = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            largo = -1
        if largo < 0:
            self._texto(400, "Content-Length no válido")
            return None
        if largo > MAX_CUERPO:
            # Se lee y tira (hasta un límite) para que el cliente reciba el 413 y no un corte de conexión
            restante = min(largo, MAX_DESCARTE)
            while restante > 0:
                trozo = self.rfile.read(min(restante, 65536))
                if not trozo:
                    break
                restante -= len(trozo)
            self._texto(413, "Petición demasiado grande")
            return None
        return self.rfile.read(largo) if largo else b""

    def _formulario_recibido(self) -> dict[str, str] | None | bool:
        """Campos del cuerpo urlencoded; False si ya se respondió; None si están mal formados."""
        cuerpo = self._leer_cuerpo()
        if cuerpo is None:
            return False
        try:
            return _campos(cuerpo.decode("utf-8"))
        except UnicodeDecodeError:
            return None

    # --- Despacho -----------------------------------------------------------------------

    def _despachar(self, rutas: dict) -> None:
        self._respondido = False
        ruta = self._ruta()
        manejador = rutas.get(ruta)
        try:
            if manejador is None:
                self._texto(404, "No encontrado")
            else:
                manejador()
        except Exception:
            _log.exception("Error atendiendo %s %s", self.command, ruta[:200])
            if not self._respondido:
                if ruta == RUTA_VERIFICAR:
                    self._responder(401, b"", None, SIN_CACHE)  # nunca un 500 hacia nginx
                else:
                    self._texto(500, "Error interno")

    def do_GET(self) -> None:
        self._despachar({
            RUTA_META_RECURSO: self._meta_recurso,
            RUTA_META_RECURSO + RUTA_MCP: self._meta_recurso,
            RUTA_META_SERVIDOR: self._meta_servidor,
            RUTA_META_SERVIDOR + RUTA_MCP: self._meta_servidor,
            RUTA_AUTHORIZE: self._authorize_get,
            RUTA_VERIFICAR: self._verificar,
        })

    def do_POST(self) -> None:
        self._despachar({
            RUTA_REGISTER: self._register,
            RUTA_AUTHORIZE: self._authorize_post,
            RUTA_TOKEN: self._token,
        })

    # --- Metadatos y registro -----------------------------------------------------------

    def _meta_recurso(self) -> None:
        url = self.server.url
        self._json(200, {"resource": url + RUTA_MCP, "authorization_servers": [url], "bearer_methods_supported": ["header"]})

    def _meta_servidor(self) -> None:
        url = self.server.url
        self._json(200, {
            "issuer": url,
            "authorization_endpoint": url + RUTA_AUTHORIZE,
            "token_endpoint": url + RUTA_TOKEN,
            "registration_endpoint": url + RUTA_REGISTER,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(METODOS_AUTH),
        })

    def _register(self) -> None:
        cuerpo = self._leer_cuerpo()
        if cuerpo is None:
            return
        try:
            datos = json.loads(cuerpo)
        except ValueError:  # JSON mal formado o no UTF-8
            datos = {}
        datos = datos if isinstance(datos, dict) else {}
        status, respuesta = registrar(self.server.config.secreto, datos, self.server.config.redirecciones_extra)
        _log.info(
            "POST /register desde %s: client_name=%s redirect_uris=%.300r resultado=%s",
            self._ip_log(), _limpio(datos.get("client_name")), datos.get("redirect_uris"), respuesta.get("error") or status,
        )
        self._json(status, respuesta, SIN_CACHE)

    # --- /authorize ---------------------------------------------------------------------

    def _cliente_y_destino(self, client_id: str | None, redirect_uri: str | None) -> tuple[dict | None, str]:
        """(cliente, "") si client_id y redirect_uri valen; (None, motivo) si no."""
        cliente = leer_cliente(self.server.config.secreto, client_id)
        if cliente is None:
            return None, "client_id no válido"
        if not redirect_uri or redirect_uri not in cliente.get("r", []):
            return None, "redirect_uri no registrada para este cliente"
        if not redireccion_permitida(redirect_uri, self.server.config.redirecciones_extra):
            return None, "redirect_uri no permitida"
        return cliente, ""

    def _authorize_get(self) -> None:
        p = _campos(self.path.split("?", 1)[1] if "?" in self.path else "")
        if p is None:
            self._texto(400, "Solicitud no válida: parámetros mal formados o repetidos")
            return
        redirect_uri = p.get("redirect_uri")
        cliente, motivo = self._cliente_y_destino(p.get("client_id"), redirect_uri)
        if cliente is None:
            # Cliente o redirect_uri no válidos: error en la página, NUNCA redirigir (RFC 6749 4.1.2.1)
            _log.warning("GET /authorize rechazado desde %s: %s", self._ip_log(), motivo)
            self._texto(400, "Solicitud no válida: " + motivo)
            return
        state = p.get("state")
        if state is not None and len(state) > MAX_STATE:
            self._redirigir(_con_parametros(redirect_uri, {"error": "invalid_request", "error_description": "state demasiado largo"}))
            return
        if p.get("response_type") != "code":
            self._redirigir(_con_parametros(redirect_uri, {"error": "unsupported_response_type", "state": state}))
            return
        challenge = p.get("code_challenge") or ""
        if p.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(challenge):
            self._redirigir(_con_parametros(redirect_uri, {"error": "invalid_request", "error_description": "PKCE S256 obligatorio", "state": state}))
            return
        peticion = _firmar_peticion(self.server.config.secreto, {
            "cid": p["client_id"], "ru": redirect_uri, "st": state, "cc": challenge,
            "exp": time.time() + SEGUNDOS_FORMULARIO,
        })
        _log.info("GET /authorize desde %s: cliente=%s", self._ip_log(), _limpio(cliente.get("n")))
        self._formulario(peticion, cliente, redirect_uri)

    def _authorize_post(self) -> None:
        f = self._formulario_recibido()
        if f is False:
            return
        config = self.server.config
        peticion = (f or {}).get("peticion")
        datos = _leer_peticion(config.secreto, peticion)
        cliente, motivo = self._cliente_y_destino(datos["cid"], datos["ru"]) if datos else (None, "campo firmado ausente, manipulado o caducado")
        if f is None or datos is None or cliente is None:
            _log.warning("POST /authorize rechazado desde %s: %s", self._ip_log(), "formulario mal formado" if f is None else motivo)
            self._texto(400, MENSAJE_PETICION_CADUCADA)
            return
        usuario = f.get("usuario", "").strip()
        password = f.get("password", "")
        redirect_uri = datos["ru"]
        nombre = _limpio(cliente.get("n"))

        def repetir(error: str, status: int = 200, cabeceras: dict[str, str] | None = None) -> None:
            # Mismo campo firmado: se puede reintentar sin volver a empezar desde el cliente
            self._formulario(peticion, cliente, redirect_uri, usuario[:MAX_USUARIO], error, status, cabeceras)

        if not usuario or not password:
            repetir(MENSAJE_FALTAN_DATOS)
            return
        if len(usuario) > MAX_USUARIO or len(password) > MAX_PASSWORD:
            repetir(MENSAJE_LOGIN_FALLIDO)
            return
        if ":" in usuario:
            # La autenticación básica parte en el primer ':': 'admin:abc' + 'def' probaría la clave
            # 'abc:def' de admin con una clave de bloqueo distinta en cada intento. Ningún login lo lleva.
            _log.warning("Login fallido de %s (cliente %s) desde %s: ':' en el usuario", _limpio(usuario), nombre, self._ip_log())
            repetir(MENSAJE_LOGIN_FALLIDO)
            return
        bloqueos = self.server.bloqueos
        # Los fallos se cuentan por cuenta de Grafana, no por lo escrito: el login y el email de la
        # misma cuenta comparten contador. Si no hay cuenta, por lo escrito (no hay nada que proteger).
        # La cuenta se resuelve antes del cupo: de ella depende cuál le toca.
        try:
            cuenta = self.server.grafana.cuenta(usuario)
        except GrafanaNoDisponible as e:
            _log.warning("Grafana no responde: login de %s (cliente %s) desde %s sin comprobar, no cuenta como fallo: %s",
                         _limpio(usuario), nombre, self._ip_log(), _limpio(e, 200))
            repetir(MENSAJE_GRAFANA_NO_DISPONIBLE, 503, REINTENTAR)
            return
        # El bloqueo por cuenta es temporal (Bloqueos.espera) y el admin no lo tiene (ver Config.admin)
        es_admin = bool(config.admin) and cuenta is not None and cuenta.login.lower() == config.admin.lower()
        if es_admin:
            cupo, tipo = self.server.cupo_admin, "admin"
        elif cuenta is not None:
            cupo, tipo = self.server.cupo_global, "existentes"
        else:
            cupo, tipo = self.server.cupo_inexistentes, "inexistentes"
            if self.server.cupo_global.bloqueado(CLAVE_GLOBAL):
                # Misma respuesta que con un usuario que existe: si no, el 429 diría quién existe
                _log.warning("Login de %s (cliente %s) desde %s rechazado (429): cupo global de fallos lleno",
                             _limpio(usuario), nombre, self._ip_log())
                repetir(MENSAJE_CUPO_GLOBAL, 429, REINTENTAR_CUPO)
                return
        # Primero el cupo: lleno, ni se pregunta a Grafana la contraseña ni se toca el contador del usuario
        if not cupo.intentar(CLAVE_GLOBAL):
            if tipo == "inexistentes":
                # El usuario no existe: «usuario o contraseña incorrectos» es la respuesta correcta y
                # no distingue este caso del de una contraseña mala
                _log.warning("Login de %s (cliente %s) desde %s rechazado: cupo de usuarios inexistentes lleno",
                             _limpio(usuario), nombre, self._ip_log())
                repetir(MENSAJE_LOGIN_FALLIDO)
            elif not cupo.bloqueado(CLAVE_GLOBAL):
                # Sin bloqueo vigente lo llenan intentos aún en curso, no fallos
                _log.warning("Login de %s (cliente %s) desde %s aplazado (503): cupo %s lleno de intentos en curso",
                             _limpio(usuario), nombre, self._ip_log(), tipo)
                repetir(MENSAJE_INTENTOS_EN_CURSO, 503, REINTENTAR_EN_CURSO)
            else:
                _log.warning("Login de %s (cliente %s) desde %s rechazado (429): cupo %s de fallos lleno",
                             _limpio(usuario), nombre, self._ip_log(), tipo)
                repetir(MENSAJE_CUPO_GLOBAL, 429, REINTENTAR_CUPO)
            return
        if es_admin:
            claves = []
        elif cuenta is not None:
            claves = [f"cuenta:{cuenta.id}"]
        else:
            claves = ["login:" + usuario.lower()]
        ip = self._ip_bloqueo()
        if ip:
            claves.append("ip:" + ip)
        # Reserva atómica del intento: con comprobar y apuntar por separado, N peticiones en
        # paralelo pasarían todas antes de que se registrara ningún fallo
        if not bloqueos.intentar(*claves):
            cupo.liberar(CLAVE_GLOBAL)
            # Ni se pregunta a Grafana: así no se puede seguir probando contraseñas
            if not any(bloqueos.bloqueado(clave) for clave in claves):
                # Sin bloqueo vigente, el contador lo llenan intentos aún en curso (con Grafana colgado,
                # cada uno espera hasta 5 s). La contraseña no se ha comprobado: se pide reintentar
                # en vez de darla por mala
                _log.warning("Login de %s (cliente %s) desde %s aplazado (503): otros intentos siguen en curso",
                             _limpio(usuario), nombre, self._ip_log())
                repetir(MENSAJE_INTENTOS_EN_CURSO, 503, REINTENTAR_EN_CURSO)
                return
            _log.warning("Login bloqueado por intentos de %s (cliente %s) desde %s", _limpio(usuario), nombre, self._ip_log())
            repetir(MENSAJE_LOGIN_FALLIDO)
            return
        try:
            validado = self.server.grafana.validar_password(usuario, password)
        except GrafanaNoDisponible as e:
            # La contraseña no se ha llegado a comprobar: no es un fallo ni puede acabar en bloqueo
            for clave in claves:
                bloqueos.liberar(clave)
            cupo.liberar(CLAVE_GLOBAL)
            _log.warning("Grafana no responde: login de %s (cliente %s) desde %s sin comprobar, no cuenta como fallo: %s",
                         _limpio(usuario), nombre, self._ip_log(), _limpio(e, 200))
            repetir(MENSAJE_GRAFANA_NO_DISPONIBLE, 503, REINTENTAR)
            return
        except BaseException:
            for clave in claves:
                bloqueos.liberar(clave)  # sin esto la reserva quedaría colgada y la clave bloqueada
            cupo.liberar(CLAVE_GLOBAL)
            raise
        if not validado:
            for clave in claves:
                bloqueos.fallo(clave)
            cupo.fallo(CLAVE_GLOBAL)
            _log.warning("Login fallido de %s (cliente %s) desde %s", _limpio(usuario), nombre, self._ip_log())
            repetir(MENSAJE_LOGIN_FALLIDO)
            return
        # Contraseña correcta: se limpia el contador del login y se devuelve la reserva de la IP sin
        # limpiarlo (con la IP, una cuenta válida serviría para seguir probando otras)
        if not es_admin:
            bloqueos.acierto(claves[0])
        for clave in claves[0 if es_admin else 1:]:
            bloqueos.liberar(clave)
        # Un acierto no vacía el cupo: con una cuenta válida se podría seguir probando otras
        cupo.liberar(CLAVE_GLOBAL)
        login, uid = validado
        if not _LOGIN_VALIDO.fullmatch(login):
            _log.warning("Login %s rechazado: caracteres no admitidos en una cabecera (cliente %s)", _limpio(login), nombre)
            repetir(MENSAJE_LOGIN_NO_ADMITIDO)
            return
        code = self.server.codigos.guardar({
            "login": login, "uid": uid, "cid": datos["cid"], "ru": redirect_uri, "cc": datos["cc"],
            "aut": time.time(),  # login con contraseña: de aquí cuentan los 90 días y el «no válido antes de»
        })
        _log.info("Login correcto de %s (cliente %s) desde %s", _limpio(login), nombre, self._ip_log())
        self._redirigir(_con_parametros(redirect_uri, {"code": code, "state": datos.get("st")}))

    # --- /token -------------------------------------------------------------------------

    def _token(self) -> None:
        f = self._formulario_recibido()
        if f is False:
            return
        if f is None:
            self._error_token("invalid_request", "Parámetros mal formados o repetidos")
            return
        config = self.server.config
        client_id, client_secret, metodo = credenciales_cliente(self.headers.get("Authorization"), f)
        grant_type = f.get("grant_type")
        if grant_type not in ("authorization_code", "refresh_token"):
            self._error_token("unsupported_grant_type", "Solo authorization_code y refresh_token")
            return
        if metodo == "client_secret_basic" and f.get("client_id") and f.get("client_id") != client_id:
            self._error_token("invalid_request", "client_id distinto en la cabecera y en el formulario")
            return
        renovacion = None
        if grant_type == "authorization_code":
            if not (f.get("code") and f.get("code_verifier") and client_id):
                self._error_token("invalid_request", "code, code_verifier y client_id obligatorios")
                return
        else:
            if not f.get("refresh_token"):
                self._error_token("invalid_request", "refresh_token obligatorio")
                return
            renovacion = verificar(config.secreto, f["refresh_token"], "renovacion")
            if not client_id and renovacion:
                client_id = renovacion.get("cid")  # cliente público que no repite su client_id
            if not client_id:
                self._error_token("invalid_grant", "Token de renovación no válido o caducado")
                return
        # Autenticación del cliente antes de mirar el grant (no consume el código si falla)
        cliente = leer_cliente(config.secreto, client_id)
        if cliente is None:
            self._error_token("invalid_client", "client_id no válido", 401)
            return
        if not cliente_autenticado(config.secreto, cliente, client_id, client_secret, metodo):
            self._error_token("invalid_client", "client_secret no válido", 401)
            return
        nombre = _limpio(cliente.get("n"))
        if grant_type == "authorization_code":
            # El código se borra al leerlo: un segundo intento, bueno o malo, ya no vale
            emision = self.server.codigos.canjear(f["code"])
            verifier = f["code_verifier"]
            if (
                emision is None
                or emision["cid"] != client_id
                or (f.get("redirect_uri") and f["redirect_uri"] != emision["ru"])
                or not _VERIFIER.fullmatch(verifier)
                or not pkce_valido(verifier, emision["cc"])
            ):
                self._error_token("invalid_grant", "Código no válido o caducado")
                return
            login = emision["login"]
            uid = emision["uid"]
            aut = emision["aut"]
            accion = "emitidos"
        else:
            if renovacion is None or renovacion.get("cid") != client_id:
                self._error_token("invalid_grant", "Token de renovación no válido o caducado")
                return
            login = renovacion.get("sub")
            uid = renovacion.get("uid")
            aut = _instante_aut(renovacion)
            if not isinstance(login, str) or not _es_id(uid) or aut is None:
                # Sin uid o sin aut: token anterior a atar los tokens al id del usuario o a la caducidad
                # absoluta; se repite el login
                self._error_token("invalid_grant", "Token de renovación no válido o caducado")
                return
            if segundos_renovacion(aut) <= 0:
                self._error_token("invalid_grant", "Sesión caducada: han pasado 90 días desde el login")
                return
            try:
                usuario = self.server.grafana.estado_usuario(login, uid)
            except GrafanaNoDisponible as e:
                # Antes de gastar el token: el cliente lo conserva y reintenta con él. Un invalid_grant
                # le haría tirarlo y obligaría a repetir el login.
                _log.warning("Grafana no responde: renovación de %s (cliente %s) desde %s aplazada (503): %s",
                             _limpio(login), nombre, self._ip_log(), _limpio(e, 200))
                self._json(503, {"error": "temporarily_unavailable", "error_description": MENSAJE_RENOVACION_NO_DISPONIBLE},
                           {**SIN_CACHE, **REINTENTAR})
                return
            if not usuario.activo:
                self._error_token("invalid_grant", "El usuario ya no existe o está desactivado en Pulse")
                return
            if self.server.sesion_revocada(login, aut, usuario):
                self._error_token("invalid_grant", "Sesión revocada o contraseña cambiada: hay que volver a entrar")
                return
            if not self.server.estado.gastar(renovacion.get("jti"), float(renovacion["exp"])):
                self._error_token("invalid_grant", "Token de renovación ya usado")
                return
            accion = "renovados"
        # Ni el token de acceso ni el de renovación pasan de los 90 días desde el login
        ahora = time.time()
        restante = segundos_renovacion(aut, ahora)
        acceso = int(min(SEGUNDOS_ACCESO, restante))
        respuesta = {
            "access_token": emitir(config.secreto, login, "acceso", client_id, acceso, ahora=ahora, uid=uid, aut=aut),
            "token_type": "Bearer",
            "expires_in": acceso,
            "refresh_token": emitir(config.secreto, login, "renovacion", client_id, restante, ahora=ahora, uid=uid, aut=aut),
        }
        _log.info("Tokens %s para %s (cliente %s) desde %s", accion, _limpio(login), nombre, self._ip_log())
        self._json(200, respuesta, SIN_CACHE)

    # --- /oauth/verificar ---------------------------------------------------------------

    def _verificar(self) -> None:
        def rechazar(motivo: str) -> None:
            _log.info("Verificación rechazada desde %s: %s", self._ip_log(), motivo)
            self._responder(401, b"", None, SIN_CACHE)

        tipo, _, token = (self.headers.get("Authorization") or "").partition(" ")
        token = token.strip()
        if tipo.lower() != "bearer" or not token:
            rechazar("sin token Bearer")
            return
        datos = verificar(self.server.config.secreto, token, "acceso")
        login = datos.get("sub") if datos else None
        uid = datos.get("uid") if datos else None
        if not isinstance(login, str) or not _LOGIN_VALIDO.fullmatch(login):
            rechazar("token no válido o caducado")
            return
        if not _es_id(uid):
            rechazar("token sin id de usuario")
            return
        aut = _instante_aut(datos)
        if aut is None:
            rechazar("token sin instante de login (anterior a la caducidad absoluta)")
            return
        try:
            usuario = self.server.grafana.estado_usuario(login, uid)
        except GrafanaNoDisponible as e:
            # Ni 200 (no se sabe si sigue activo) ni 401 (el cliente tiraría sus credenciales): 503.
            # nginx lo trata como error del auth_request y /mcp responde 503 con Retry-After
            _log.warning("Grafana no responde: verificación de %s desde %s aplazada (503): %s",
                         _limpio(login), self._ip_log(), _limpio(e, 200))
            self._responder(503, b"", None, SIN_CACHE)
            return
        if not usuario.activo:
            rechazar(f"usuario {_limpio(login)} no existe o está desactivado en Grafana")
            return
        if self.server.sesion_revocada(login, aut, usuario):
            rechazar(f"sesión de {_limpio(login)} revocada o contraseña cambiada")
            return
        self._responder(200, b"", None, {CABECERA_USUARIO: login, **SIN_CACHE})
