# Tokens firmados (HMAC-SHA256) y PKCE S256. Las renovaciones gastadas y el «no válido antes de» de
# cada usuario se guardan en estado.py. Solo biblioteca estándar. Nunca se registran tokens ni secretos.
import base64
import hashlib
import hmac
import json
import secrets
import time

SEGUNDOS_CODIGO = 300
SEGUNDOS_ACCESO = 3600
# Cada renovación da otro token de renovación de 30 días, pero nunca más allá de 90 días desde el
# login (claim 'aut'): pasado ese plazo hay que volver a entrar con usuario y contraseña
SEGUNDOS_RENOVACION = 30 * 86400
SEGUNDOS_SESION_MAXIMA = 90 * 86400

TIPOS = ("acceso", "renovacion")


def _b64url(datos: bytes) -> str:
    """Base64 URL-safe sin relleno '='."""
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode("ascii")


def _b64url_dec(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _firmar(secreto: bytes, payload_b64: str) -> bytes:
    # Prefijo propio: un token nunca vale como client_id ni como campo de formulario, y al revés
    return hmac.new(secreto, b"token:" + payload_b64.encode("ascii"), hashlib.sha256).digest()


def emitir(secreto, login, tipo, client_id, segundos, ahora=None, uid=None, aut=None):
    """Emite un token 'b64url(json).b64url(hmac)'.

    `uid`: id del usuario en Grafana (claim 'uid'). `aut`: instante del login con usuario y contraseña
    del que viene el token (claim 'aut'; por defecto, ahora): se conserva en cada renovación y marca la
    caducidad absoluta y el «no válido antes de» del usuario. 'iat': instante de emisión."""
    if tipo not in TIPOS:
        raise ValueError("tipo de token no válido")
    ahora = time.time() if ahora is None else ahora
    datos = {
        "sub": login,
        "typ": tipo,
        "cid": client_id,
        "iat": ahora,
        "aut": ahora if aut is None else aut,
        "exp": ahora + segundos,
        "jti": secrets.token_hex(16),
    }
    if uid is not None:
        datos["uid"] = uid
    payload = _b64url(json.dumps(datos, separators=(",", ":")).encode("utf-8"))
    return payload + "." + _b64url(_firmar(secreto, payload))


def verificar(secreto, token, tipo, ahora=None):
    """Devuelve los claims o None si es inválido. Nunca lanza."""
    try:
        ahora = time.time() if ahora is None else ahora
        partes = token.split(".")
        if len(partes) != 2:
            return None
        payload, firma = partes
        esperada = _firmar(secreto, payload)
        if not hmac.compare_digest(esperada, _b64url_dec(firma)):
            return None
        datos = json.loads(_b64url_dec(payload).decode("utf-8"))
        if not isinstance(datos, dict) or datos.get("typ") != tipo:
            return None
        if float(datos["exp"]) <= ahora:
            return None
        return datos
    except Exception:
        return None


def pkce_valido(verifier, challenge):
    """Comprueba PKCE (solo S256, RFC 7636)."""
    try:
        calculado = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        return hmac.compare_digest(calculado.encode("ascii"), challenge.encode("ascii"))
    except Exception:
        return False


def segundos_renovacion(aut, ahora=None):
    """Vida del próximo token de renovación de una sesión iniciada en `aut`: 30 días, recortados para
    no pasar de 90 días desde el login. 0 o menos: la sesión ya ha llegado a su caducidad absoluta."""
    ahora = time.time() if ahora is None else ahora
    return min(SEGUNDOS_RENOVACION, aut + SEGUNDOS_SESION_MAXIMA - ahora)
