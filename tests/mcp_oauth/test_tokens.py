# Tests de tokens firmados, PKCE y caducidad absoluta de pulse-oauth.
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import os
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth import servidor  # noqa: E402
from pulse_oauth.clientes import _firmar_cliente, leer_cliente  # noqa: E402
from pulse_oauth.tokens import (  # noqa: E402
    SEGUNDOS_RENOVACION, SEGUNDOS_SESION_MAXIMA, emitir, pkce_valido, segundos_renovacion, verificar,
)

S = b"secreto-de-prueba"


def test_ida_y_vuelta():
    t = emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000)
    assert verificar(S, t, "acceso", ahora=1001)["sub"] == "uxiop"


def test_caducado():
    t = emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000)
    assert verificar(S, t, "acceso", ahora=4601) is None


def test_tipo_cruzado():
    t = emitir(S, "uxiop", "renovacion", "c1", 3600, ahora=1000)
    assert verificar(S, t, "acceso", ahora=1001) is None


def test_firma_manipulada():
    t = emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000)
    payload, firma = t.split(".")
    c = "A" if payload[5] != "A" else "B"
    malo = payload[:5] + c + payload[6:] + "." + firma
    assert verificar(S, malo, "acceso", ahora=1001) is None
    assert verificar(b"otro", t, "acceso", ahora=1001) is None


def test_basura():
    for t in ("x", "", "a.b.c", "!!.!!"):
        assert verificar(S, t, "acceso") is None


def test_pkce():
    v = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    c = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert pkce_valido(v, c) is True
    assert pkce_valido("otro", c) is False


def test_iat_y_aut():
    # iat: emisión; aut: login del que viene (por defecto, el mismo instante) y se conserva al renovar
    datos = verificar(S, emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000), "acceso", ahora=1001)
    assert datos["iat"] == 1000 and datos["aut"] == 1000
    datos = verificar(S, emitir(S, "uxiop", "renovacion", "c1", 3600, ahora=5000, aut=1000), "renovacion", ahora=5001)
    assert datos["iat"] == 5000 and datos["aut"] == 1000


def test_segundos_renovacion_con_tope_de_90_dias():
    assert SEGUNDOS_SESION_MAXIMA == 90 * 86400 and SEGUNDOS_RENOVACION == 30 * 86400
    # Recién entrado: 30 días
    assert segundos_renovacion(1000, ahora=1000) == SEGUNDOS_RENOVACION
    # A 10 días del tope: solo 10 días, aunque se renueve
    aut = 1000
    ahora = aut + SEGUNDOS_SESION_MAXIMA - 10 * 86400
    assert segundos_renovacion(aut, ahora=ahora) == 10 * 86400
    # En el tope o pasado: 0 o menos (la sesión ya no se renueva)
    assert segundos_renovacion(aut, ahora=aut + SEGUNDOS_SESION_MAXIMA) == 0
    assert segundos_renovacion(aut, ahora=aut + SEGUNDOS_SESION_MAXIMA + 1) < 0


def test_uid():
    t = emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000, uid=7)
    assert verificar(S, t, "acceso", ahora=1001)["uid"] == 7
    # Sin uid el claim no aparece (el servidor rechaza esos tokens)
    assert "uid" not in verificar(S, emitir(S, "uxiop", "acceso", "c1", 3600, ahora=1000), "acceso", ahora=1001)


def test_separacion_de_dominios():
    # Mismo secreto y mismo cuerpo: un client_id o un campo de formulario no valen como token, ni al revés
    datos = {"cc": "x", "cid": "c1", "exp": 9e9, "jti": "j", "r": [], "ru": "x", "sub": "uxiop", "typ": "acceso", "uid": 7}
    assert verificar(S, _firmar_cliente(S, datos), "acceso") is None
    assert verificar(S, servidor._firmar_peticion(S, datos), "acceso") is None
    t = emitir(S, "uxiop", "acceso", "c1", 3600, uid=7)
    assert leer_cliente(S, t) is None
    assert servidor._leer_peticion(S, t) is None
