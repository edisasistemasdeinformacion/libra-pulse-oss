# Arranque de pulse-oauth:  python3 -m pulse_oauth  (desde el directorio que contiene pulse_oauth).
# Configuración por variables de entorno; nunca se registran secretos ni contraseñas.
# Revocar las sesiones OAuth (los tokens emitidos hasta ahora) de un usuario o de todos:
#   python3 -m pulse_oauth revocar <login>
#   python3 -m pulse_oauth revocar --todos
import logging
import os
import sqlite3
import sys
from collections.abc import Mapping
from urllib.parse import urlsplit

from .estado import FICHERO_ESTADO, TODOS, EstadoTokens
from .grafana import Grafana
from .servidor import _LOGIN_VALIDO, Config, crear_servidor

FICHERO_SECRETO = "/data/pulse-oauth/secreto"
# Entrada interna de nginx a Grafana (entrypoint.sh): Grafana solo acepta la cabecera del auth proxy
# desde nginx, y nginx solo la deja pasar con el secreto de cada arranque (PULSE_SECRETO_INTERNO)
URL_GRAFANA = "http://127.0.0.1:3001"
MIN_SECRETO = 16  # bytes: con menos, la firma HMAC se podría atacar por fuerza bruta

_log = logging.getLogger("pulse_oauth")


class ErrorConfig(Exception):
    pass


def _url_publica(entorno: Mapping[str, str]) -> str:
    """PULSE_URL_PUBLICA normalizada como en entrypoint.sh: sin espacios ni '/' final."""
    return "".join((entorno.get("PULSE_URL_PUBLICA") or "").split()).rstrip("/")


def _con_ruta(url: str) -> bool:
    # Las rutas OAuth y los metadatos se sirven en la raíz del host: una URL con ruta no funcionaría
    return bool(urlsplit(url).path)


def leer_config(entorno: Mapping[str, str], fichero_secreto: str = FICHERO_SECRETO) -> Config:
    """Config desde el entorno; ErrorConfig con un mensaje claro si falta algo o no vale."""
    url = _url_publica(entorno)
    partes = urlsplit(url)
    if (
        partes.scheme not in ("http", "https") or not partes.netloc or partes.path
        or partes.query or partes.fragment
    ):
        raise ErrorConfig("PULSE_URL_PUBLICA no válida: debe ser http(s)://host[:puerto], sin ruta, ? ni #")
    secreto = (entorno.get("PULSE_SECRETO_OAUTH") or "").strip().encode("utf-8")
    if not secreto:
        try:
            with open(fichero_secreto, "rb") as fichero:
                secreto = fichero.read().rstrip(b"\r\n")
        except OSError as e:
            raise ErrorConfig(f"Sin PULSE_SECRETO_OAUTH y no se puede leer {fichero_secreto}: {e.strerror}") from e
    if len(secreto) < MIN_SECRETO:
        raise ErrorConfig(f"El secreto OAuth debe tener al menos {MIN_SECRETO} bytes")
    extra = tuple(t.strip() for t in (entorno.get("PULSE_OAUTH_REDIRECCIONES") or "").split(",") if t.strip())
    return Config(
        url_publica=url,
        secreto=secreto,
        redirecciones_extra=extra,
        ip_confiable=bool((entorno.get("PULSE_PROXY_CONFIABLE") or "").strip()),
        admin=(entorno.get("GRAFANA_ADMIN_USER") or "").strip(),
    )


USO_REVOCAR = "Uso: python3 -m pulse_oauth revocar <login> | --todos"


def revocar(argumentos: list[str], fichero: str = FICHERO_ESTADO) -> int:
    """Invalida todas las sesiones OAuth del usuario (o de todos, con --todos) iniciadas hasta ahora: sus
    tokens de acceso y de renovación dejan de valer y hay que volver a entrar con usuario y contraseña."""
    if len(argumentos) != 1 or not argumentos[0].strip():
        print(USO_REVOCAR, file=sys.stderr)
        return 2
    objetivo = argumentos[0].strip()
    login = TODOS if objetivo == "--todos" else objetivo
    directorio = os.path.dirname(fichero)
    if not os.path.isdir(directorio):
        print(f"No existe {directorio}: pulse-oauth no ha arrancado nunca y no hay tokens que revocar.", file=sys.stderr)
        return 1
    try:
        estado = EstadoTokens(fichero)
        try:
            estado.invalidar(login)
        finally:
            estado.cerrar()
        if getattr(os, "geteuid", lambda: -1)() == 0:
            # docker exec entra como root: el fichero tiene que seguir siendo de telemetry (dueño del directorio)
            dueno = os.stat(directorio)
            os.chown(fichero, dueno.st_uid, dueno.st_gid)
    except (OSError, sqlite3.Error) as e:
        print(f"No se puede actualizar {fichero}: {e}", file=sys.stderr)
        return 1
    if login == TODOS:
        print("Revocadas las sesiones OAuth de todos los usuarios: tendrán que volver a conectar su asistente.")
    else:
        print(f"Revocadas las sesiones OAuth de {objetivo}: tendrá que volver a conectar su asistente.")
    return 0


def main(entorno: Mapping[str, str] | None = None, argumentos: list[str] | None = None) -> int:
    if argumentos and argumentos[0] == "revocar":
        return revocar(argumentos[1:])
    if argumentos:
        print(USO_REVOCAR, file=sys.stderr)
        return 2
    entorno = os.environ if entorno is None else entorno
    if not (entorno.get("PULSE_URL_PUBLICA") or "").strip():
        _log.warning("PULSE_URL_PUBLICA no definida: pulse-oauth no arranca y /mcp sigue admitiendo solo token de cuenta de servicio")
        return 0
    if _con_ruta(_url_publica(entorno)):
        # Igual que entrypoint.sh: se trata como no definida y OAuth queda desactivado
        _log.warning("PULSE_URL_PUBLICA con ruta no admitida (debe ser http(s)://host[:puerto]): pulse-oauth no arranca "
                     "y /mcp sigue admitiendo solo token de cuenta de servicio")
        return 0
    usuario = entorno.get("GRAFANA_ADMIN_USER") or ""
    try:
        # Los usuarios se comprueban como este usuario por el auth proxy de Grafana, sin contraseña:
        # va en la cabecera X-WEBAUTH-USER, así que tiene que caber en ella
        if not _LOGIN_VALIDO.fullmatch(usuario):
            raise ErrorConfig("GRAFANA_ADMIN_USER es obligatoria y va en la cabecera del auth proxy de Grafana: "
                              "solo caracteres ASCII imprimibles, sin espacios al principio ni al final")
        secreto_interno = (entorno.get("PULSE_SECRETO_INTERNO") or "").strip()
        if not secreto_interno:
            raise ErrorConfig("Falta PULSE_SECRETO_INTERNO (lo genera entrypoint.sh en cada arranque): "
                              "sin él no se puede preguntar a Grafana por el auth proxy")
        config = leer_config(entorno)
    except ErrorConfig as e:
        _log.error("pulse-oauth no arranca: %s", e)
        return 1
    try:
        # Abre también el estado persistente de los tokens (FICHERO_ESTADO)
        servidor = crear_servidor(config, Grafana(URL_GRAFANA, usuario, secreto_interno=secreto_interno))
    except (OSError, sqlite3.Error) as e:
        _log.error("pulse-oauth no arranca: no puede escuchar o no puede abrir %s: %s", FICHERO_ESTADO, e)
        return 1
    host, puerto = servidor.server_address[:2]
    _log.info("pulse-oauth escuchando en %s:%s para %s", host, puerto, config.url_publica)
    if config.redirecciones_extra:
        _log.info("Redirecciones OAuth extra de PULSE_OAUTH_REDIRECCIONES: %s", ", ".join(config.redirecciones_extra))
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sys.exit(main(argumentos=sys.argv[1:]))
