# Validación de usuarios contra Grafana (API HTTP). Solo biblioteca estándar.
# Nunca se registran contraseñas ni cabeceras Authorization.
import base64
import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple
from urllib.parse import quote

TIMEOUT = 5  # segundos por petición a Grafana
CACHE_SEGUNDOS = 60
# Grafana contesta que ahora no puede (408 Request Timeout, 429 Too Many Requests): no es un "no"
TRANSITORIOS = frozenset({408, 429})
# En la consulta como admin, un 401 o un 403 es Grafana rechazando esa consulta (auth proxy
# desactivado, GRAFANA_ADMIN_USER que no existe o no es administrador del servidor...), no una
# respuesta sobre el usuario consultado
RECHAZO_ADMIN = frozenset({401, 403})
# Cabecera del auth proxy de Grafana ([auth.proxy] header_name en entrypoint.sh). Grafana solo la
# acepta desde nginx (whitelist = 127.0.0.2): pulse-oauth pregunta por la entrada interna de nginx
# (127.0.0.1:3001), que exige el secreto de cada arranque en CABECERA_INTERNA.
CABECERA_AUTH_PROXY = "X-WEBAUTH-USER"
CABECERA_INTERNA = "X-Pulse-Interno"


class GrafanaNoDisponible(Exception):
    """Grafana no puede decir si el usuario vale: no responde (red, timeout, 5xx o respuesta truncada),
    pide esperar (408, 429) o rechaza la consulta como admin (401, 403).
    No es un "no": nunca se cachea.

    El mensaje describe el fallo para el log; nunca lleva contraseñas ni cabeceras."""


class UsuarioGrafana(NamedTuple):
    """Usuario validado: login real y su id en Grafana (los tokens se atan a ese id)."""

    login: str
    id: int


class EstadoUsuario(NamedTuple):
    """Estado del usuario en Grafana. `actualizado`: última modificación del usuario (updatedAt, en
    segundos epoch; None si Grafana no la da). Grafana la mueve al cambiar la contraseña."""

    activo: bool
    actualizado: float | None


def _instante(texto: object) -> float | None:
    """Fecha ISO 8601 de Grafana (p. ej. '2026-12-16T10:00:00Z') en segundos epoch; None si no vale."""
    if not isinstance(texto, str) or not texto:
        return None
    try:
        fecha = datetime.fromisoformat(texto.replace("Z", "+00:00"))
    except ValueError:
        return None
    if fecha.tzinfo is None:
        return None
    return fecha.timestamp()


def _es_id(valor: object) -> bool:
    # bool es subclase de int: True no es un id
    return isinstance(valor, int) and not isinstance(valor, bool)


def _basic(usuario: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{usuario}:{password}".encode("utf-8")).decode("ascii")


def _fallo_de_grafana(codigo: int, como_admin: bool) -> str | None:
    """Motivo para el log si el código HTTP es un fallo de Grafana y no un "no" sobre el usuario; None si es un "no"."""
    if codigo >= 500 or codigo in TRANSITORIOS:
        return f"HTTP {codigo}"
    if como_admin and codigo in RECHAZO_ADMIN:
        return (f"HTTP {codigo}: Grafana rechaza la consulta como admin por el auth proxy "
                "(¿existe GRAFANA_ADMIN_USER en Grafana y es administrador del servidor?)")
    return None


class Grafana:
    def __init__(
        self,
        url: str,
        admin_usuario: str,
        abrir: Callable = urllib.request.urlopen,
        reloj: Callable[[], float] = time.time,
        secreto_interno: str = "",
    ):
        self._url = url.rstrip("/")
        # Secreto de la entrada interna de nginx: va en todas las peticiones (también las de
        # validar_password, que llegan a Grafana sin cabecera del auth proxy)
        self._interna = {CABECERA_INTERNA: secreto_interno} if secreto_interno else {}
        # La consulta de usuarios va como el admin por el auth proxy, sin su contraseña: así no le
        # afecta el bloqueo del admin por contraseñas malas en /login, que cualquiera puede provocar
        self._admin = {CABECERA_AUTH_PROXY: admin_usuario}
        self._abrir = abrir
        self._reloj = reloj
        self._lock = threading.Lock()
        # (login, id) -> (estado, instante en que caduca)
        self._cache: dict[tuple[str, int], tuple[EstadoUsuario, float]] = {}

    def _get(self, ruta: str, cabeceras: dict[str, str], como_admin: bool = False) -> dict | None:
        """JSON de la respuesta 200; None si Grafana contesta otra cosa (401, 404...).
        Lanza GrafanaNoDisponible si Grafana no responde (red, timeout, 5xx o respuesta truncada),
        si pide esperar (408, 429) o, con como_admin, si rechaza la consulta como admin (401, 403)."""
        peticion = urllib.request.Request(self._url + ruta, headers={**cabeceras, **self._interna})
        try:
            with self._abrir(peticion, timeout=TIMEOUT) as r:
                if r.status != 200:
                    fallo = _fallo_de_grafana(r.status, como_admin)
                    if fallo:
                        raise GrafanaNoDisponible(fallo)
                    return None
                datos = json.loads(r.read())
        except urllib.error.HTTPError as e:  # subclase de URLError y de OSError: va primero
            e.close()
            fallo = _fallo_de_grafana(e.code, como_admin)
            if fallo:
                raise GrafanaNoDisponible(fallo) from e  # Grafana mal, no un "no"
            return None
        except http.client.HTTPException as e:  # p. ej. IncompleteRead: no es OSError
            raise GrafanaNoDisponible(f"respuesta incompleta: {type(e).__name__}") from e
        except OSError as e:  # URLError, timeouts, conexión rechazada
            raise GrafanaNoDisponible(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__) from e
        except ValueError:  # JSON mal formado
            return None
        return datos if isinstance(datos, dict) else None

    def validar_password(self, usuario: str, password: str) -> UsuarioGrafana | None:
        """Login real e id de Grafana si el usuario (login o email) y la contraseña valen; None si no.

        Lanza GrafanaNoDisponible si Grafana no responde o pide esperar: no se sabe si valen (no es
        un fallo). Aquí un 401 o un 403 sí es un "no": se prueban las credenciales del propio usuario."""
        datos = self._get("/api/user", {"Authorization": _basic(usuario, password)})
        if not datos:
            return None
        login, uid = datos.get("login"), datos.get("id")
        if not (isinstance(login, str) and login and _es_id(uid)):
            return None
        return UsuarioGrafana(login, uid)

    def cuenta(self, login_o_email: str) -> UsuarioGrafana | None:
        """Cuenta de Grafana (login real e id) a la que corresponde lo escrito en el login, sea el
        login o el email; None si no hay ninguna. Para contar los intentos fallidos por cuenta: si no,
        «admin» y «admin@empresa.com» tendrían cada uno su contador.

        Como el admin por el auth proxy, sin contraseña y sin caché. Lanza GrafanaNoDisponible igual
        que usuario_activo."""
        datos = self._get("/api/users/lookup?loginOrEmail=" + quote(login_o_email, safe=""),
                          self._admin, como_admin=True)
        if not datos:
            return None
        login, uid = datos.get("login"), datos.get("id")
        if not (isinstance(login, str) and login and _es_id(uid)):
            return None
        return UsuarioGrafana(login, uid)

    def usuario_activo(self, login: str, uid: int) -> bool:
        """True si el usuario existe en Grafana, no está desactivado y sigue siendo el mismo (mismo id).
        Ver estado_usuario."""
        return self.estado_usuario(login, uid).activo

    def estado_usuario(self, login: str, uid: int) -> EstadoUsuario:
        """Si el usuario existe en Grafana, no está desactivado y sigue siendo el mismo (mismo id), y
        cuándo se modificó por última vez.

        Comparar el id evita que un usuario borrado y vuelto a crear con el mismo login (p. ej. por
        el auth proxy de Grafana con auto_sign_up) herede los tokens del anterior.
        Se pregunta como el admin por el auth proxy, sin contraseña. Caché de 60 s por (login, id),
        también negativa. Lanza GrafanaNoDisponible si Grafana no responde (red, timeout, 5xx o
        respuesta truncada), pide esperar (408, 429) o rechaza la consulta como admin (401, 403):
        eso no se cachea. Si se cacheara como inactivo, dejaría sin sesión a todos los usuarios."""
        if not _es_id(uid):
            return EstadoUsuario(False, None)
        clave = (login, uid)
        ahora = self._reloj()
        with self._lock:
            self._cache = {k: v for k, v in self._cache.items() if v[1] > ahora}
            if clave in self._cache:
                return self._cache[clave][0]
        # GrafanaNoDisponible sale tal cual, antes de tocar la caché
        datos = self._get("/api/users/lookup?loginOrEmail=" + quote(login, safe=""), self._admin, como_admin=True)
        activo = (
            datos is not None
            and datos.get("isDisabled") is False
            and _es_id(datos.get("id"))
            and datos["id"] == uid
        )
        estado = EstadoUsuario(activo, _instante(datos.get("updatedAt")) if activo else None)
        with self._lock:
            self._cache[clave] = (estado, ahora + CACHE_SEGUNDOS)
        return estado
