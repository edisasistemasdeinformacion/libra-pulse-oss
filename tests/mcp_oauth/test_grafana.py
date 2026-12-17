# Tests de la validación contra Grafana de pulse-oauth (con un `abrir` falso).
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import base64
import http.client
import io
import json
import os
import sys
import urllib.error
from urllib.parse import quote

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth.grafana import EstadoUsuario, Grafana, GrafanaNoDisponible, UsuarioGrafana, _instante  # noqa: E402


class Respuesta:
    """Imita la respuesta de urlopen: gestor de contexto con .status y .read()."""

    def __init__(self, cuerpo, status=200):
        self.status = status
        self._cuerpo = json.dumps(cuerpo).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._cuerpo


class Abrir:
    """`abrir` falso: devuelve respuestas preparadas o lanza la excepción preparada."""

    def __init__(self, resultado):
        self.resultado = resultado
        self.peticiones = []

    def __call__(self, peticion, timeout=None):
        self.peticiones.append((peticion, timeout))
        if isinstance(self.resultado, BaseException):
            raise self.resultado
        return self.resultado


def error_http(codigo):
    return urllib.error.HTTPError("http://grafana/x", codigo, "err", {}, io.BytesIO(b"{}"))


class Truncada(Respuesta):
    """Respuesta cortada a medias: read() lanza IncompleteRead (no es OSError)."""

    def read(self):
        raise http.client.IncompleteRead(b"{")


# Grafana no responde o pide esperar (408, 429): no es un "no" (ni None ni False), así que lanza
# GrafanaNoDisponible y nunca se cachea. Cada valor crea lo que devuelve o lanza el `abrir` falso.
CAIDAS = {
    "http_500": lambda: error_http(500),
    "http_503": lambda: error_http(503),
    "http_502_sin_excepcion": lambda: Respuesta({}, status=502),
    "http_408": lambda: error_http(408),
    "http_429": lambda: error_http(429),
    "http_429_sin_excepcion": lambda: Respuesta({}, status=429),
    "url_error": lambda: urllib.error.URLError("caído"),
    "conexion_rechazada": lambda: ConnectionRefusedError(111, "Connection refused"),
    "timeout": lambda: TimeoutError("timed out"),
    "lectura_truncada": lambda: Truncada({}),
}


class Reloj:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def grafana(abrir, reloj=None):
    return Grafana("http://grafana:3000/", "admin", abrir=abrir, reloj=reloj or Reloj())


def basic(usuario, clave):
    return "Basic " + base64.b64encode(f"{usuario}:{clave}".encode("utf-8")).decode("ascii")


def test_password_ok_devuelve_login_e_id_de_grafana():
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 7}))
    assert grafana(abrir).validar_password("uxio@edisa.com", "pw") == UsuarioGrafana("uxiop", 7)
    peticion, timeout = abrir.peticiones[0]
    assert peticion.full_url == "http://grafana:3000/api/user"
    assert peticion.get_header("Authorization") == basic("uxio@edisa.com", "pw")
    # El login prueba las credenciales del propio usuario por Basic, nunca por el auth proxy
    assert peticion.get_header("X-webauth-user") is None
    assert timeout is not None and timeout <= 10


@pytest.mark.parametrize("codigo", [400, 401, 403, 404])
def test_password_mala(codigo):
    # Con las credenciales del propio usuario, 401, 403 y los demás 4xx (salvo 408 y 429) son un
    # "no" definitivo: None, no Grafana caído
    assert grafana(Abrir(error_http(codigo))).validar_password("uxiop", "mala") is None


@pytest.mark.parametrize("caida", CAIDAS.values(), ids=CAIDAS.keys())
def test_password_grafana_caido_lanza(caida):
    abrir = Abrir(caida())
    g = grafana(abrir)
    with pytest.raises(GrafanaNoDisponible) as error:
        g.validar_password("uxiop", "pw-secreta")
    # El mensaje sirve para el log: ni la contraseña ni la cabecera Authorization
    assert "pw-secreta" not in str(error.value)
    assert basic("uxiop", "pw-secreta").split()[1] not in str(error.value)
    # Nada cacheado: con Grafana de vuelta, la siguiente llamada vuelve a preguntar
    abrir.resultado = Respuesta({"login": "uxiop", "id": 7})
    assert g.validar_password("uxiop", "pw-secreta") == UsuarioGrafana("uxiop", 7)
    assert len(abrir.peticiones) == 2


def test_password_sin_login_en_respuesta():
    assert grafana(Abrir(Respuesta({"id": 3}))).validar_password("uxiop", "pw") is None


def test_cuenta_por_login_o_email():
    # El contador de fallos del login va por cuenta: login y email llevan a la misma
    abrir = Abrir(Respuesta({"login": "admin", "id": 1, "email": "admin@empresa.com"}))
    assert grafana(abrir).cuenta("admin@empresa.com") == UsuarioGrafana("admin", 1)
    peticion, _ = abrir.peticiones[0]
    assert peticion.full_url.endswith("/api/users/lookup?loginOrEmail=" + quote("admin@empresa.com", safe=""))
    assert peticion.get_header("X-webauth-user") == "admin"
    assert peticion.get_header("Authorization") is None
    assert grafana(Abrir(error_http(404))).cuenta("nadie") is None
    with pytest.raises(GrafanaNoDisponible):
        grafana(Abrir(error_http(503))).cuenta("admin")


def test_activo():
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 7, "isDisabled": False}))
    assert grafana(abrir).usuario_activo("uxio pazos@x", 7) is True
    peticion, _ = abrir.peticiones[0]
    assert peticion.full_url == "http://grafana:3000/api/users/lookup?loginOrEmail=" + quote("uxio pazos@x", safe="")
    # Como el admin por el auth proxy de Grafana (entrada interna de nginx), sin contraseña: no le afecta
    # que el admin quede bloqueado por contraseñas malas en /login
    assert peticion.get_header("X-webauth-user") == "admin"
    assert peticion.get_header("Authorization") is None


def test_desactivado():
    assert grafana(Abrir(Respuesta({"id": 7, "isDisabled": True}))).usuario_activo("uxiop", 7) is False


def test_no_existe():
    assert grafana(Abrir(error_http(404))).usuario_activo("nadie", 7) is False


def test_cache_60s():
    reloj = Reloj(1000.0)
    abrir = Abrir(Respuesta({"id": 7, "isDisabled": False}))
    g = grafana(abrir, reloj)
    assert g.usuario_activo("uxiop", 7) is True
    reloj.t = 1059.0
    assert g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 1
    reloj.t = 1061.0
    assert g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 2


def test_cache_negativa():
    reloj = Reloj(1000.0)
    abrir = Abrir(error_http(404))
    g = grafana(abrir, reloj)
    assert g.usuario_activo("nadie", 7) is False
    reloj.t = 1030.0
    assert g.usuario_activo("nadie", 7) is False
    assert len(abrir.peticiones) == 1


def test_cache_negativa_de_otro_4xx():
    # Un 4xx que no es fallo de Grafana ni rechazo del admin (p. ej. 400) es un "no", como el 404:
    # se cachea 60 s
    reloj = Reloj(1000.0)
    abrir = Abrir(error_http(400))
    g = grafana(abrir, reloj)
    assert g.usuario_activo("uxiop", 7) is False
    reloj.t = 1059.0
    assert g.usuario_activo("uxiop", 7) is False
    assert len(abrir.peticiones) == 1
    abrir.resultado = Respuesta({"login": "uxiop", "id": 7, "isDisabled": False})
    reloj.t = 1061.0
    assert g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 2


ADMIN_RECHAZADO = {
    "http_401": lambda: error_http(401),
    "http_403": lambda: error_http(403),
    "http_401_sin_excepcion": lambda: Respuesta({}, status=401),
}


@pytest.mark.parametrize("rechazo", ADMIN_RECHAZADO.values(), ids=ADMIN_RECHAZADO.keys())
def test_activo_admin_rechazado_lanza_y_no_se_cachea(rechazo):
    # La consulta va como el admin por el auth proxy: un 401/403 es Grafana rechazándola (auth proxy
    # desactivado, GRAFANA_ADMIN_USER que no existe o no es administrador del servidor), no que el
    # usuario no exista (eso es un 404). Cacheado como inactivo, todos perderían la sesión.
    abrir = Abrir(rechazo())
    g = grafana(abrir)
    for _ in range(2):
        with pytest.raises(GrafanaNoDisponible) as error:
            g.usuario_activo("uxiop", 7)
        assert "consulta como admin" in str(error.value)
        assert "GRAFANA_ADMIN_USER" in str(error.value)  # qué revisar, en el log
    assert len(abrir.peticiones) == 2  # cada llamada vuelve a preguntar
    # Grafana vuelve a aceptar al admin: se pregunta otra vez y esa respuesta sí se cachea
    abrir.resultado = Respuesta({"login": "uxiop", "id": 7, "isDisabled": False})
    assert g.usuario_activo("uxiop", 7) is True
    assert g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 3


@pytest.mark.parametrize("caida", CAIDAS.values(), ids=CAIDAS.keys())
def test_activo_grafana_caido_lanza_y_no_se_cachea(caida):
    abrir = Abrir(caida())
    g = grafana(abrir)
    for _ in range(2):
        with pytest.raises(GrafanaNoDisponible):
            g.usuario_activo("uxiop", 7)
    assert len(abrir.peticiones) == 2  # cada llamada vuelve a preguntar
    # Grafana de vuelta: se pregunta otra vez y esa respuesta sí se cachea
    abrir.resultado = Respuesta({"login": "uxiop", "id": 7, "isDisabled": False})
    assert g.usuario_activo("uxiop", 7) is True
    assert g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 3


def test_caida_no_borra_un_negativo_cacheado():
    # El 404 se cachea 60 s como siempre; mientras dura, ni se pregunta (aunque Grafana caiga)
    reloj = Reloj(1000.0)
    abrir = Abrir(error_http(404))
    g = grafana(abrir, reloj)
    assert g.usuario_activo("nadie", 7) is False
    abrir.resultado = urllib.error.URLError("caído")
    reloj.t = 1059.0
    assert g.usuario_activo("nadie", 7) is False
    assert len(abrir.peticiones) == 1
    reloj.t = 1061.0
    with pytest.raises(GrafanaNoDisponible):
        g.usuario_activo("nadie", 7)


def test_200_sin_isdisabled_es_inactivo():
    assert grafana(Abrir(Respuesta({"login": "uxiop", "id": 7}))).usuario_activo("uxiop", 7) is False


def test_password_sin_id_o_id_no_entero():
    for cuerpo in ({"login": "uxiop"}, {"login": "uxiop", "id": "7"}, {"login": "uxiop", "id": True}):
        assert grafana(Abrir(Respuesta(cuerpo))).validar_password("uxiop", "pw") is None


def test_recreado_con_otro_id_es_inactivo():
    # Mismo login, otro id: el usuario se borró y se volvió a crear (p. ej. auth proxy con auto_sign_up)
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 8, "isDisabled": False}))
    assert grafana(abrir).usuario_activo("uxiop", 7) is False
    for cuerpo in ({"login": "uxiop", "isDisabled": False}, {"login": "uxiop", "id": "7", "isDisabled": False}):
        assert grafana(Abrir(Respuesta(cuerpo))).usuario_activo("uxiop", 7) is False


def test_cache_por_login_e_id():
    reloj = Reloj(1000.0)
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 8, "isDisabled": False}))
    g = grafana(abrir, reloj)
    assert g.usuario_activo("uxiop", 8) is True
    # El positivo del id 8 no vale para el id 7: consulta propia, y negativa
    assert g.usuario_activo("uxiop", 7) is False
    assert len(abrir.peticiones) == 2
    assert g.usuario_activo("uxiop", 8) is True and g.usuario_activo("uxiop", 7) is False
    assert len(abrir.peticiones) == 2


def test_uid_no_entero_ni_consulta():
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 7, "isDisabled": False}))
    g = grafana(abrir)
    assert g.usuario_activo("uxiop", None) is False and g.usuario_activo("uxiop", "7") is False
    assert g.usuario_activo("uxiop", True) is False
    assert abrir.peticiones == []


def test_secreto_interno_en_todas_las_peticiones():
    # pulse-oauth habla con Grafana por la entrada interna de nginx, que exige el
    # secreto de cada arranque: va en la consulta como admin y en la de contraseña (#68)
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 7, "isDisabled": False}))
    g = Grafana("http://127.0.0.1:3001", "admin", abrir=abrir, reloj=Reloj(), secreto_interno="s3cr3t0")
    g.validar_password("uxiop", "pw")
    g.usuario_activo("uxiop", 7)
    assert len(abrir.peticiones) == 2
    for peticion, _ in abrir.peticiones:
        assert peticion.get_header("X-pulse-interno") == "s3cr3t0"


def test_sin_secreto_interno_no_hay_cabecera():
    abrir = Abrir(Respuesta({"login": "uxiop", "id": 7}))
    grafana(abrir).validar_password("uxiop", "pw")
    assert abrir.peticiones[0][0].get_header("X-pulse-interno") is None


# --- updatedAt: fecha de la última modificación (cambio de contraseña) -------------------


def test_estado_con_updated_at():
    abrir = Abrir(Respuesta({"id": 7, "isDisabled": False, "updatedAt": "2026-12-16T18:40:47Z"}))
    estado = grafana(abrir).estado_usuario("uxiop", 7)
    assert estado == EstadoUsuario(True, 1797446447.0)


def test_estado_sin_updated_at_o_no_valido():
    for valor in (None, "", "ayer", 12345, "2026-12-16T18:40:47"):
        cuerpo = {"id": 7, "isDisabled": False}
        if valor is not None:
            cuerpo["updatedAt"] = valor
        assert grafana(Abrir(Respuesta(cuerpo))).estado_usuario("uxiop", 7) == EstadoUsuario(True, None), valor


def test_estado_inactivo_sin_fecha():
    abrir = Abrir(Respuesta({"id": 7, "isDisabled": True, "updatedAt": "2026-12-16T18:40:47Z"}))
    assert grafana(abrir).estado_usuario("uxiop", 7) == EstadoUsuario(False, None)


def test_estado_cacheado_con_su_fecha():
    reloj = Reloj(1000.0)
    abrir = Abrir(Respuesta({"id": 7, "isDisabled": False, "updatedAt": "2026-12-16T18:40:47+01:00"}))
    g = grafana(abrir, reloj)
    primero = g.estado_usuario("uxiop", 7)
    assert primero.actualizado == 1797442847.0
    reloj.t = 1059.0
    assert g.estado_usuario("uxiop", 7) == primero and g.usuario_activo("uxiop", 7) is True
    assert len(abrir.peticiones) == 1


def test_instante():
    assert _instante("1970-01-01T00:00:10Z") == 10.0
    assert _instante("1970-01-01T01:00:10+01:00") == 10.0
    assert _instante("1970-01-01T00:00:10") is None  # sin zona horaria no se sabe
