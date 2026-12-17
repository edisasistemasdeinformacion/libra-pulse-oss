# Aplica la configuración de BD Oracle del wizard de Pulse sin reiniciar el
# contenedor: valida, escribe oracle-databases.yaml, regenera la config del
# exporter y las conexiones del informe Statspack, reinicia solo el exporter y
# el informe Statspack y deja Inicio (pulse-inicio) como página de inicio.
import contextlib
import errno
import hmac
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass

from config_bd import escribir_yaml, leer_entradas, validar_entradas
import generar_config_oracle

UID_INICIO = "pulse-inicio"
# Páginas de inicio que ponía Pulse antes de Inicio: se pasan a pulse-inicio una
# sola vez (marca en /data). Después solo se rellena la preferencia vacía: si
# alguien elige otra, también oracle-resumen o galileo-overview, se respeta.
UIDS_ANTERIORES_DE_PULSE = ("", "oracle-resumen", "galileo-overview")
MARCA_INICIO = "/data/grafana/.inicio-pulse-migrado"
# Login que se puede mandar tal cual en X-WEBAUTH-USER (misma regla que
# _LOGIN_VALIDO de pulse-oauth): ASCII imprimible, sin espacios al principio ni
# al final. urllib manda la cabecera en latin-1 y un nombre con tildes no
# coincidiría con el usuario de Grafana.
_LOGIN_VALIDO = re.compile(r"[!-~](?:[ -~]{0,254}[!-~])?")
# Entrada interna de nginx a Grafana (entrypoint.sh): la única por la que Grafana
# acepta el auth proxy (X-WEBAUTH-USER). Exige el secreto de cada arranque.
URL_GRAFANA_INTERNA = "http://127.0.0.1:3001"
URL_PREFERENCIAS = URL_GRAFANA_INTERNA + "/api/org/preferences"
TARGETS_ORACLE = [{"targets": ["127.0.0.1:9161"]}]
# Ficheros que genera generar_config_oracle.py en rutas.salida (conexiones.json
# es el del informe Statspack)
GENERADOS = ("config.yaml", "oracle-metrics.toml", "conexiones.json")


def cabecera_interna():
    """Secreto de la entrada interna a Grafana (PULSE_SECRETO_INTERNO, lo genera
    entrypoint.sh en cada arranque). Sin él, nada: nginx responderá 403."""
    secreto = os.environ.get("PULSE_SECRETO_INTERNO", "")
    return {"X-Pulse-Interno": secreto} if secreto else {}


def viene_de_nginx(cabeceras):
    """True si la petición trae el secreto de cada arranque en X-Pulse-Interno.

    Solo nginx lo añade al reenviar a los servicios locales: una petición que
    Grafana haga por su cuenta a 127.0.0.1 (webhook de alertas de un Editor, o
    una redirección) no lo conoce, y sus cabeceras de identidad no valen. Sin
    secreto en el entorno, nada pasa (falla cerrado)."""
    secreto = os.environ.get("PULSE_SECRETO_INTERNO", "")
    recibido = cabeceras.get("X-Pulse-Interno") or ""
    return bool(secreto) and hmac.compare_digest(recibido.encode("utf-8", "replace"),
                                                 secreto.encode("utf-8"))


@dataclass
class Rutas:
    dbs: str = "/data/oracle-exporter/oracle-databases.yaml"
    omitido: str = "/data/oracle-exporter/.wizard-omitido"
    bandera: str = "/run/pulse-config/wizard-pendiente"
    base: str = "/opt/oracle-exporter/oracle-exporter-base.yaml"
    toml: str = "/opt/oracle-exporter/oracle-metrics.toml"
    salida: str = "/run/oracle-exporter"
    alert: str = "/etc/alloy/oracle-alert-targets.json"
    sqltext: str = "/etc/alloy/oracle-sqltext-targets.json"
    targets: str = "/etc/alloy/oracle-targets.json"


class Sistema:
    """Acciones sobre el sistema (supervisord y Grafana); sustituible en tests."""

    def __init__(self, ejecutar=subprocess.run, http=urllib.request.urlopen,
                 marca_inicio=MARCA_INICIO):
        self._ejecutar = ejecutar
        self._http = http
        self._marca_inicio = marca_inicio

    def reiniciar_exporter(self):
        self._ejecutar(["supervisorctl", "restart", "oracle-exporter"],
                       check=True, timeout=60, capture_output=True)

    def reiniciar_statspack(self):
        """El informe Statspack recuerda hasta reiniciarse las conexiones con
        usuario o contraseña rechazados y guarda informes en caché: así usa ya
        la configuración nueva."""
        self._ejecutar(["supervisorctl", "restart", "informe-statspack"],
                       check=True, timeout=60, capture_output=True)

    def _peticion(self, metodo, datos=None):
        # auth proxy de Grafana por la entrada interna de nginx: sin la
        # contraseña del admin
        usuario = os.environ.get("GRAFANA_ADMIN_USER", "")
        if not _LOGIN_VALIDO.fullmatch(usuario):
            raise ValueError("GRAFANA_ADMIN_USER vacío o no válido para el auth proxy "
                             "(solo ASCII imprimible, sin espacios en los extremos)")
        cabeceras = {"X-WEBAUTH-USER": usuario, **cabecera_interna()}
        cuerpo = None
        if datos is not None:
            cuerpo = json.dumps(datos).encode("utf-8")
            cabeceras["Content-Type"] = "application/json"
        return urllib.request.Request(URL_PREFERENCIAS, data=cuerpo,
                                      headers=cabeceras, method=metodo)

    def dashboard_inicio(self):
        """Deja Inicio (pulse-inicio) como página de inicio de la organización.
        La primera vez (sin la marca) también cambia las que ponía Pulse antes
        (oracle-resumen, galileo-overview); después solo la preferencia vacía, y
        una elegida por alguien se respeta. La usan el wizard y el entrypoint."""
        migrar = not os.path.exists(self._marca_inicio)
        cambiables = UIDS_ANTERIORES_DE_PULSE if migrar else ("",)
        with self._http(self._peticion("GET"), timeout=10) as r:
            actual = json.loads(r.read().decode("utf-8"))
        if actual.get("homeDashboardUID", "") in cambiables:
            actual["homeDashboardUID"] = UID_INICIO
            with self._http(self._peticion("PUT", actual), timeout=10) as r:
                r.read()
        if migrar:
            # Solo tras cambiarla: si Grafana falla, se reintenta en el siguiente
            _escribir_atomico(self._marca_inicio, b"")


def _leer_bytes(ruta):
    """Lee el fichero sin seguir enlaces: un enlace plantado en un directorio de
    telemetry se trata como si no hubiera fichero (si no, root copiaría su
    destino al restaurar la configuración anterior)."""
    try:
        return generar_config_oracle.leer_sin_enlaces(ruta)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:
            return None
        raise


def _en_directorio(ruta, accion):
    """Ejecuta accion(nombre, dir_fd) relativa al descriptor del directorio, que
    se abre sin seguir un enlace (ver generar_config_oracle._abrir_directorio):
    si telemetry cambia el directorio por un enlace, no se toca su destino.
    Devuelve False si el directorio es un enlace."""
    try:
        dfd = generar_config_oracle._abrir_directorio(os.path.dirname(os.path.abspath(ruta)))
    except OSError as e:
        if e.errno == errno.ELOOP:
            return False
        raise
    try:
        accion(os.path.basename(ruta), dfd)
    finally:
        os.close(dfd)
    return True


def _borrar(ruta):
    try:
        if os.name == "nt":
            os.remove(ruta)
        else:
            _en_directorio(ruta, lambda nombre, dfd: os.remove(nombre, dir_fd=dfd))
    except FileNotFoundError:
        pass


def _escribir_atomico(ruta, contenido, privado=False):
    """Escribe en un temporal aleatorio del mismo directorio y lo mueve con
    os.replace, sin seguir enlaces (ver generar_config_oracle.escribir_sin_enlaces)."""
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    generar_config_oracle.escribir_sin_enlaces(ruta, contenido, 0o600 if privado else 0o644)


def _chown_telemetry(ruta):
    """El exporter y el informe Statspack corren como telemetry: solo se cambia
    el propietario si ese usuario existe."""
    if os.name == "nt":
        return
    try:
        import pwd
        usuario = pwd.getpwnam("telemetry")
        # sin seguir enlaces ni en el fichero (solo cambia el propietario del
        # enlace) ni en el directorio (por descriptor)
        _en_directorio(ruta, lambda nombre, dfd: os.chown(
            nombre, usuario.pw_uid, usuario.pw_gid, dir_fd=dfd, follow_symlinks=False))
    except (KeyError, OSError):
        pass


def _escribir_json(ruta, valor):
    _escribir_atomico(ruta, json.dumps(valor).encode("utf-8"))


def _generar(rutas):
    """Ejecuta el generador y devuelve (código, mensajes de stderr)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        codigo = generar_config_oracle.main([rutas.dbs, rutas.base, rutas.toml,
                                             rutas.salida, rutas.alert, rutas.sqltext])
    # El servicio corre como root y el generador crea los ficheros con permisos
    # 600: sin esto ni el exporter ni el informe Statspack (los dos corren como
    # telemetry) podrían leerlos.
    for nombre in GENERADOS:
        ruta = os.path.join(rutas.salida, nombre)
        if os.path.exists(ruta):
            _chown_telemetry(ruta)
    return codigo, [l.strip() for l in err.getvalue().splitlines() if l.strip()]


def _borrar_generados(rutas):
    for nombre in GENERADOS:
        _borrar(os.path.join(rutas.salida, nombre))


def _quitar_config(rutas):
    _borrar_generados(rutas)
    _escribir_json(rutas.alert, [])
    _escribir_json(rutas.sqltext, [])
    _escribir_json(rutas.targets, [])
    _escribir_atomico(rutas.omitido, b"")
    # el fichero de configuración se borra el último, cuando lo demás ya está hecho
    _borrar(rutas.dbs)


def _rollback(rutas, anterior):
    """Deja dbs y los generados coherentes con la configuración anterior.
    Devuelve los mensajes de los problemas que haya tenido el propio rollback."""
    problemas = []
    try:
        if anterior is None:
            _borrar(rutas.dbs)
        else:
            _escribir_atomico(rutas.dbs, anterior, privado=True)
            _chown_telemetry(rutas.dbs)
    except OSError as e:
        return [f"No se pudo restaurar la configuración anterior: {e}"]
    try:
        if anterior is None:
            _borrar_generados(rutas)
            _escribir_json(rutas.alert, [])
            _escribir_json(rutas.sqltext, [])
        else:
            codigo, mensajes = _generar(rutas)
            if codigo != 0:
                problemas.append("No se pudo regenerar la configuración anterior: "
                                 + "; ".join(mensajes or [f"código {codigo}"]))
    except OSError as e:
        problemas.append(f"No se pudieron restaurar los ficheros generados: {e}")
    return problemas


def aplicar(entradas, rutas, sistema, vaciar=False):
    """Aplica la lista de BD. Devuelve {"ok", "errores", "avisos"}.

    Una lista vacía borra la configuración entera: solo con vaciar=True (el
    usuario lo ha confirmado). Si no, es un error y no se toca nada: una lista
    vacía por una carga fallida en el navegador no puede borrar el fichero."""
    if not entradas and not vaciar:
        return {"ok": False, "avisos": [], "errores": [
            "No hay ninguna base de datos que guardar. Para quitarlas todas hay que "
            "confirmarlo expresamente."]}
    errores = validar_entradas(entradas) if entradas else []
    if errores:
        return {"ok": False, "errores": errores, "avisos": []}
    avisos = []
    try:
        if entradas:
            anterior = _leer_bytes(rutas.dbs)
            # sobre el fichero anterior: conserva comentarios y BD comentadas
            previo = anterior.decode("utf-8-sig") if anterior is not None else None
            _escribir_atomico(rutas.dbs, escribir_yaml(entradas, previo).encode("utf-8"),
                              privado=True)
            try:
                codigo, mensajes = _generar(rutas)
                if codigo != 0:
                    detalle = mensajes or [f"el generador devolvió el código {codigo}"]
                    return {"ok": False, "errores": detalle + _rollback(rutas, anterior),
                            "avisos": []}
                _chown_telemetry(rutas.dbs)
                _borrar(rutas.omitido)
                _escribir_json(rutas.targets, TARGETS_ORACLE)
            except OSError as e:
                # fallo después de escribir dbs: deshacer todo
                return {"ok": False,
                        "errores": [f"No se pudo escribir la configuración: {e}"]
                        + _rollback(rutas, anterior), "avisos": []}
        else:
            _quitar_config(rutas)
    except OSError as e:
        return {"ok": False, "errores": [f"No se pudo escribir la configuración: {e}"],
                "avisos": []}
    for accion, args in ((sistema.reiniciar_exporter, ()), (sistema.reiniciar_statspack, ()),
                         (sistema.dashboard_inicio, ())):
        try:
            accion(*args)
        except Exception as e:  # el fallo de Grafana o supervisord no invalida lo guardado
            print(f"[oracle] {accion.__name__}: {e}", file=sys.stderr)
            avisos.append(f"{accion.__name__}: {e}")
    try:
        _borrar(rutas.bandera)
    except OSError as e:
        avisos.append(f"No se pudo borrar la bandera del wizard: {e}")
    return {"ok": True, "errores": [], "avisos": avisos}


def omitir(rutas):
    """El usuario decide no configurar Oracle: el wizard no vuelve a aparecer."""
    _escribir_atomico(rutas.omitido, b"")
    _borrar(rutas.bandera)


def wizard_pendiente(rutas):
    """Pendiente si no hay BD configuradas y el usuario no lo ha omitido."""
    if os.path.exists(rutas.omitido):
        return False
    datos = _leer_bytes(rutas.dbs)
    if datos is None:
        return True
    return not leer_entradas(datos.decode("utf-8-sig"))
