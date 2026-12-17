# Clientes OAuth sin estado (registro dinámico RFC 7591) y redirecciones permitidas.
# Portado de GAL_MCP (galileo_mcp/oauth.py) sin FastAPI. Solo biblioteca estándar.
# Los client_id llevan sus datos firmados con HMAC-SHA256: no se guarda nada.
# Nunca se registran secretos.
import base64
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import SplitResult, unquote, urlsplit

from .tokens import _b64url, _b64url_dec

_log = logging.getLogger(__name__)

# Métodos de autenticación del cliente en /token. Los confidenciales (así se registra
# Power Platform) reciben un client_secret derivado de su client_id: no se guarda nada.
METODOS_AUTH = ("none", "client_secret_post", "client_secret_basic")

# Destinos a los que se entrega el code tras el login: solo clientes MCP conocidos.
# Sin esta lista, cualquiera podría registrar su propia redirect_uri, mandar el enlace
# de /authorize a un usuario y quedarse con su token tras un login legítimo.
# Cada entrada es esquema://host[:puerto]/ruta y debe coincidir exacta; si la ruta acaba
# en /*, vale cualquier ruta bajo esa carpeta (clientes con una URI por conector o usuario).
# No van repetidores que reenvían según el state (vscode.dev/redirect, el relé de n8n
# Cloud): con ellos el code podría acabar en otra instancia. Admitir un cliente nuevo es un
# cambio de código a propósito; cada instalación puede añadir los suyos con el parámetro
# `extra`. Fuentes: documentación y foros de cada cliente (2026-11).
REDIRECCIONES_PERMITIDAS = (
    # Claude (claude.ai, Desktop, móvil); claude.com anunciado como alternativa
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    # Claude Code / Agent SDK con la app de Claude: esquema propio (visto en los logs de GAL_MCP)
    "claude://claude.ai/mcp-auth-callback/sdk",
    # ChatGPT: URI estable y URI por conector (/connector/oauth/{callback_id})
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    # Copilot Studio / Power Platform: una URI por conector bajo /redirect/
    "https://global.consent.azure-apim.net/redirect/*",
    # Microsoft 365 Copilot (agentes declarativos)
    "https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect",
    # App de Gemini: ruta por usuario bajo /r/ o /a/; Google pide admitir los tres hosts
    "https://oauth-redirect.googleusercontent.com/r/*",
    "https://oauth-redirect.googleusercontent.com/a/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
    "https://oauth-redirect-test.googleusercontent.com/r/*",
    "https://oauth-redirect-test.googleusercontent.com/a/*",
    # Gemini Enterprise: sin registro dinámico; el cliente se da de alta a mano con /register
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    # Conectores de grok.com (la URI lleva barra final)
    "https://grok.com/connectors-oauth-exchange-code/",
    # Cursor: registra a la vez su esquema propio, la web y localhost:8787
    "cursor://anysphere.cursor-mcp/oauth/callback",
    "https://www.cursor.com/agents/mcp/oauth/callback",
    # Perplexity (web y Enterprise)
    "https://www.perplexity.ai/rest/connections/oauth_callback",
    "https://enterprise.perplexity.ai/rest/connections/oauth_callback",
    # Mistral Le Chat / Vibe y el depurador de conectores de Mistral Studio
    "https://callback.mistral.ai/v1/integrations_auth/oauth2_callback",
    "https://console.mistral.ai/build/connectors/debugger/oauth-callback",
)
# Clientes de escritorio (Claude Code, VS Code, Cursor, Gemini CLI...): la propia máquina
# del usuario, cualquier puerto y ruta (RFC 8252 7.3). El code no sale de su equipo.
HOSTS_LOCALES = ("localhost", "127.0.0.1", "::1")
# Esquemas que nunca valen como destino, tampoco en `extra`
ESQUEMAS_PROHIBIDOS = ("javascript", "data", "file", "vbscript", "about", "blob")
COMODIN = "/*"


def _trocear(uri: str | None) -> SplitResult | None:
    """URI troceada si es un destino limpio; None si lleva algo con lo que torcer el destino:
    fragmento (también vacío), usuario, espacios o caracteres de control, barra invertida,
    '..' (también codificado) o un puerto no numérico."""
    if not uri or any(c <= " " or c == "\x7f" for c in uri) or "\\" in uri or "#" in uri:
        return None
    try:
        partes = urlsplit(uri)
        partes.port  # un puerto no numérico lanza ValueError
    except ValueError:
        return None
    if not partes.hostname or partes.username is not None or partes.password is not None:
        return None
    ruta = partes.path.lower()
    if ".." in ruta or "%2e" in ruta or "%2f" in ruta or "%5c" in ruta:
        return None
    if partes.scheme.lower() in ESQUEMAS_PROHIBIDOS:
        return None
    return partes


def _es_local(partes: SplitResult) -> bool:
    return partes.scheme.lower() in ("http", "https") and partes.hostname in HOSTS_LOCALES


def _entrada_valida(texto: str) -> SplitResult | None:
    """Entrada de la lista de serie o de `extra` ya troceada; None si no vale.

    Sin http (solo tiene sentido hacia la propia máquina, que ya se admite siempre aparte),
    sin ? y con el comodín, si lo lleva, solo como /* final."""
    partes = _trocear(texto)
    if partes is None or "?" in texto or partes.scheme.lower() in ("http", ""):
        return None
    ruta = partes.path[: -len(COMODIN)] if partes.path.endswith(COMODIN) else partes.path
    return None if "*" in ruta else partes


def _trocear_permitidas(uris: tuple[str, ...]) -> tuple[SplitResult, ...]:
    trozos = tuple(_entrada_valida(uri) for uri in uris)
    # Una entrada mal escrita en la lista de serie es un error de programación: fallar al importar
    malas = [uri for uri, partes in zip(uris, trozos) if partes is None]
    if malas:
        raise ValueError(f"REDIRECCIONES_PERMITIDAS con entradas no válidas: {malas}")
    return trozos


_PERMITIDAS = _trocear_permitidas(REDIRECCIONES_PERMITIDAS)


def _preparar_extra(textos: tuple[str, ...]) -> tuple[SplitResult, ...]:
    """Destinos extra de la instalación ya troceados; los no válidos se descartan con aviso."""
    validos = []
    for texto in textos:
        partes = _entrada_valida(texto)
        if partes is None:
            _log.warning("Redirección extra ignorada %.300r (esquema://host[:puerto]/ruta[/*], sin http, ? ni #)", texto)
            continue
        validos.append(partes)
    return tuple(validos)


def _coincide(partes: SplitResult, permitida: SplitResult) -> bool:
    if (partes.scheme.lower(), partes.hostname, partes.port) != (permitida.scheme.lower(), permitida.hostname, permitida.port):
        return False
    if permitida.path.endswith(COMODIN):
        carpeta = permitida.path[:-1]  # conserva la barra: /redirect/* -> /redirect/
        return partes.path.startswith(carpeta) and len(partes.path) > len(carpeta)
    return partes.path == permitida.path


def redireccion_permitida(uri: str | None, extra: tuple[str, ...] = ()) -> bool:
    """La propia máquina del usuario, un cliente MCP de REDIRECCIONES_PERMITIDAS o un destino
    añadido por la instalación (`extra`, en texto; los no válidos se descartan)."""
    partes = _trocear(uri)
    if partes is None:
        return False
    if _es_local(partes):
        return True
    # Fuera de la propia máquina, sin query: el code y el state los añade el servidor
    if "?" in uri:
        return False
    return any(_coincide(partes, permitida) for permitida in _PERMITIDAS + _preparar_extra(extra))


def _firma_cliente(secreto: bytes, cuerpo: str) -> str:
    # Prefijo propio: un client_id nunca vale como token ni como campo de formulario, y al revés
    return _b64url(hmac.new(secreto, b"cliente:" + cuerpo.encode("ascii"), hashlib.sha256).digest())


def _firmar_cliente(secreto: bytes, datos: dict) -> str:
    cuerpo = _b64url(json.dumps(datos, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{cuerpo}.{_firma_cliente(secreto, cuerpo)}"


def leer_cliente(secreto: bytes, client_id: str | None) -> dict | None:
    """Datos del cliente si el client_id lo emitió este servidor; None si no."""
    if not client_id or client_id.count(".") != 1:
        return None
    cuerpo, firma = client_id.split(".")
    try:
        esperada = _firma_cliente(secreto, cuerpo)
        if not hmac.compare_digest(firma.encode("ascii"), esperada.encode("ascii")):
            return None
        datos = json.loads(_b64url_dec(cuerpo))
    except ValueError:
        return None
    return datos if isinstance(datos, dict) else None


def secreto_cliente(secreto: bytes, client_id: str) -> str:
    """client_secret de un cliente confidencial: HMAC de su client_id, nada que guardar."""
    firma = hmac.new(secreto, b"client_secret:" + client_id.encode("utf-8"), hashlib.sha256).digest()
    return _b64url(firma)


def registrar(secreto: bytes, datos: dict, extra: tuple[str, ...] = ()) -> tuple[int, dict]:
    """Registro dinámico (RFC 7591): públicos con PKCE o confidenciales.

    Devuelve (201, respuesta) o (400, {"error": ..., "error_description": ...})."""
    datos = datos if isinstance(datos, dict) else {}
    pedidas = datos.get("redirect_uris")
    pedidas = pedidas if isinstance(pedidas, list) else []
    # Se registran solo las admitidas: VS Code o Cursor mandan varias y basta con que
    # valga una (su localhost); el resto se descarta y no se firma en el client_id
    redirects = [r for r in pedidas if isinstance(r, str) and redireccion_permitida(r, extra)]
    if not redirects:
        return 400, {
            "error": "invalid_redirect_uri",
            "error_description": "redirect_uris obligatorias: de un cliente MCP admitido o de la propia máquina (localhost)",
        }
    metodo = datos.get("token_endpoint_auth_method") or "none"
    if metodo not in METODOS_AUTH:
        return 400, {
            "error": "invalid_client_metadata",
            "error_description": "token_endpoint_auth_method admitidos: " + ", ".join(METODOS_AUTH),
        }
    nombre = str(datos.get("client_name") or "")[:100]
    emitido = int(time.time())
    cliente = {"r": redirects, "n": nombre, "t": emitido}
    if metodo != "none":
        cliente["a"] = metodo
    client_id = _firmar_cliente(secreto, cliente)
    registro = {
        "client_id": client_id,
        "client_id_issued_at": emitido,
        "client_name": nombre,
        "redirect_uris": redirects,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": metodo,
    }
    if metodo != "none":
        registro["client_secret"] = secreto_cliente(secreto, client_id)
        registro["client_secret_expires_at"] = 0
    return 201, registro


def credenciales_cliente(authorization: str | None, formulario: dict) -> tuple[str | None, str | None, str]:
    """(client_id, client_secret, método usado) de una petición a /token."""
    tipo, _, valor = (authorization or "").partition(" ")
    if tipo.lower() == "basic":
        try:
            usuario, _, clave = base64.b64decode(valor.strip()).decode("utf-8").partition(":")
        except ValueError:
            return None, None, "client_secret_basic"
        return unquote(usuario) or None, unquote(clave) or None, "client_secret_basic"
    client_id, secreto = formulario.get("client_id"), formulario.get("client_secret")
    return (str(client_id) if client_id else None), (str(secreto) if secreto else None), ("client_secret_post" if secreto else "none")


def cliente_autenticado(secreto: bytes, cliente: dict, client_id: str, client_secret: str | None, metodo: str) -> bool:
    """Un cliente público no necesita secreto; uno confidencial debe presentar el suyo por
    cualquiera de los dos métodos (Power Platform no siempre usa el que registró)."""
    if cliente.get("a", "none") == "none":
        return True
    if not client_secret:
        return False
    esperado = secreto_cliente(secreto, client_id)
    return hmac.compare_digest(client_secret.encode("utf-8"), esperado.encode("ascii"))
