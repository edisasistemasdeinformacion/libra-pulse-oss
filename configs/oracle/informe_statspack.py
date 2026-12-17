#!/usr/bin/env python3
# =============================================================================
# Libra Pulse — Intermediario del informe Statspack
# =============================================================================
# Los enlaces «Informe Statspack» de los dashboards de Oracle llegan aquí a
# través de nginx (/statspack/, con la misma protección que el resto de Pulse).
# El informe es el de U_BDINFO: lo genera el paquete PKG_SP_AWR_REPORT del
# esquema de LIBRA, al que se llama con sqlplus en dos pasos:
#   1. listar: esquema del paquete, desfase horario de la BD y snapshots
#      alrededor del instante pedido (listar_snapshots);
#   2. generar: generar_informe con los snapshots elegidos aquí; el CLOB vuelve
#      en UTF-8, en trozos base64 por DBMS_OUTPUT, con una marca final.
# Solo biblioteca estándar. Las conexiones salen de conexiones.json, que genera
# generar_config_oracle.py en el arranque y al guardar en /config/oracle/ (el
# wizard reinicia entonces este servicio). La contraseña va por stdin a sqlplus:
# nunca en la línea de órdenes, en el registro ni en las páginas.
# Ver docs/superpowers/specs/2026-12-15-pulse-statspack-design.md.
# =============================================================================
import base64
import hmac
import html
import json
import os
import re
import subprocess
import threading
import time
import traceback
from collections import OrderedDict, namedtuple
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from generar_config_oracle import mensaje_variables_no_permitidas, variable_permitida

HOST = "127.0.0.1"
PUERTO = int(os.environ.get("PULSE_STATSPACK_PUERTO", "8688"))
RUTA_CONEXIONES = os.environ.get("PULSE_STATSPACK_CONEXIONES",
                                 "/run/oracle-exporter/conexiones.json")
SQLPLUS = os.environ.get("PULSE_SQLPLUS", "/opt/oracle/instantclient/sqlplus")
RUTA_INFORME = "/statspack/informe"
TIMEOUT_LISTAR = 60
TIMEOUT_GENERAR = 300
MAX_CACHE = 20

# Valores de «All» en las variables de Grafana (${database:queryparam})
TODAS = {"$__all", ".*", "*", "All", ""}

# Variables de os.Expand de Go: nombres de un carácter especial o alfanuméricos
_ESPECIALES = set("*#$@!?-0123456789")
_RE_NOMBRE = re.compile(r"[A-Za-z0-9_]*")
_RE_ENTERO = re.compile(r"^\d{1,15}$")
_RE_USUARIO = re.compile(r"^[A-Za-z0-9_$#]{1,128}$")
_RE_URL = re.compile(r"^[^\s\"']+$")
_RE_ESQUEMA = re.compile(r"^[A-Za-z0-9_$#]{1,128}$")
_RE_RAE = re.compile(r"ORA-20100: ?(.*?)#<LIBERR>#(\w+)-(\w+)#")
_RE_ERROR = re.compile(r"^\s*((?:ORA|PLS|SP2|TNS)-\d+:.*)$", re.MULTILINE)

AYUDA_GRANTS = ("El esquema de LIBRA necesita grants directos sobre las 23 tablas "
                "PERFSTAT.STATS$* y sobre SYS.V_$INSTANCE y SYS.V_$DATABASE, y "
                "recompilar PKG_SP_AWR_REPORT con "
                "pk_libra_compila.recompila_objetos_flag('disponible_statspack'). "
                "Es lo mismo que necesita U_BDINFO (ver README de Pulse).")

# Mensajes propios si el paquete no trae texto (códigos SP-xxx de LIBRA)
MENSAJES_LIBRA = {
    "SPNODISP": ("Statspack no está disponible en el esquema de LIBRA", AYUDA_GRANTS),
    "NOCOMP": ("Los snapshots no son comparables",
               "Hubo un reinicio de la base de datos entre los dos snapshots."),
    "NOSNAP": ("No existe el snapshot", ""),
    "NOSNANT": ("No hay un snapshot anterior", ""),
    "BSMENES": ("El snapshot inicial debe ser anterior al final", ""),
    "FALPARAM": ("Faltan parámetros para el informe", ""),
}


# ── Errores ──────────────────────────────────────────────────────────────────

class ErrorInforme(Exception):
    """Error que se muestra al usuario en una página: título y detalle."""

    def __init__(self, titulo, detalle="", estado=500):
        super().__init__(titulo)
        self.titulo = titulo
        self.detalle = detalle
        self.estado = estado


class ErrorConfig(ErrorInforme):
    """Configuración de Oracle de Pulse incompleta o no válida."""

    def __init__(self, titulo, detalle=""):
        super().__init__(titulo, detalle, 503)


class ErrorAcceso(ErrorInforme):
    """Usuario o contraseña rechazados: cada intento cuenta para bloquear la cuenta."""


class ErrorPeticion(ErrorInforme):
    """Parámetros del enlace no válidos o base de datos desconocida."""

    def __init__(self, titulo, detalle="", estado=400):
        super().__init__(titulo, detalle, estado)


class HayQueElegir(Exception):
    """Hay varias bases de datos y el enlace no dice cuál."""

    def __init__(self, nombres):
        super().__init__("hay que elegir la base de datos")
        self.nombres = nombres


# ── Petición y base de datos ─────────────────────────────────────────────────

@dataclass(frozen=True)
class Peticion:
    database: object  # str o None (All, varias o ninguna)
    t: object         # ms UTC del punto pulsado, o None
    desde: object     # ms UTC del inicio del rango, o None
    hasta: object     # ms UTC del fin del rango, o None
    bases: tuple = () # BD elegidas en el dashboard si son varias (sin All)


def _nombre_variable(resto):
    """getShellName de Go: (nombre, ancho) tras un $; nombre None si Go se come
    esos caracteres por sintaxis no válida («${» sin cerrar o «${}»)."""
    if resto[0] == "{":
        if len(resto) > 2 and resto[1] in _ESPECIALES and resto[2] == "}":
            return resto[1], 3
        fin = resto.find("}", 1)
        if fin <= 1:
            return None, 0
        return resto[1:fin], fin + 1
    if resto[0] in _ESPECIALES:
        return resto[0], 1
    nombre = _RE_NOMBRE.match(resto).group(0)
    return nombre, len(nombre)


def expandir(valor, entorno):
    """Igual que el exporter, que pasa su configuración por os.Expand de Go con
    $$ = $: ${VAR} y $VAR salen del entorno. Una variable sin definir o una
    sintaxis que Go descarta son error: mejor no conectar que entrar con otra
    contraseña y bloquear la cuenta."""
    partes, i = [], 0
    while i < len(valor):
        if valor[i] != "$" or i + 1 == len(valor):
            partes.append(valor[i])
            i += 1
            continue
        nombre, ancho = _nombre_variable(valor[i + 1:])
        if nombre is None:
            raise ErrorConfig("Variable mal escrita en la configuración de Oracle",
                              "Hay un ${ sin cerrar o un ${} vacío. Para un $ en la "
                              "contraseña, escribe $$.")
        if nombre in ("", "$"):  # $ sin nombre detrás, o $$
            partes.append("$")
        elif nombre not in _ESPECIALES and not variable_permitida(nombre, entorno):
            # Lista cerrada (generar_config_oracle.variable_permitida): nunca
            # los secretos de Pulse, aunque estén en el entorno
            raise ErrorConfig("Variable no permitida en la configuración de Oracle",
                              mensaje_variables_no_permitidas([nombre], [valor]))
        elif nombre in entorno:
            partes.append(entorno[nombre])
        else:
            raise ErrorConfig("Falta una variable de entorno",
                              f"La configuración de Oracle usa ${{{nombre}}} y la variable "
                              "no está definida en el contenedor. Para un $ en la "
                              "contraseña, escribe $$.")
        i += 1 + ancho
    return "".join(partes)


def _entero(query, clave):
    valores = query.get(clave) or []
    if not valores:
        return None
    if not _RE_ENTERO.match(valores[0]):
        raise ErrorPeticion("Enlace no válido", f"El parámetro {clave} no es un instante válido.")
    return int(valores[0])


def leer_peticion(query):
    """Petición desde los parámetros de la URL (parse_qs)."""
    nombres = {v for v in query.get("var-database", []) + query.get("database", [])
               if v not in TODAS}
    bases = tuple(sorted(nombres)) if len(nombres) > 1 else ()
    database = nombres.pop() if len(nombres) == 1 else None
    t = _entero(query, "t")
    if t is not None:
        return Peticion(database, t, None, None, bases)
    desde, hasta = _entero(query, "from"), _entero(query, "to")
    if desde is None or hasta is None:
        raise ErrorPeticion("Enlace no válido",
                            "Falta el instante (t) o el rango (from y to) del informe.")
    if desde >= hasta:
        raise ErrorPeticion("Enlace no válido", "El inicio del rango debe ser anterior al fin.")
    return Peticion(database, None, desde, hasta, bases)


def elegir_base(peticion, conexiones):
    """Conexión de la BD pedida; sin BD concreta, la única de LIBRA (no CDB)
    entre las elegidas en el dashboard (con All, entre todas)."""
    candidatas = [c for c in conexiones if c.get("tipo") != "cdb"]
    if peticion.database is not None:
        for c in candidatas:
            if c["nombre"] == peticion.database:
                return c
        if any(c["nombre"] == peticion.database for c in conexiones):
            raise ErrorPeticion("Esa conexión es la del CDB",
                                f"«{peticion.database}» es la conexión a CDB$ROOT. Elige "
                                "en el dashboard la base de datos de LIBRA.")
        raise ErrorPeticion("Base de datos desconocida",
                            f"«{peticion.database}» no está configurada en Pulse.", 404)
    if peticion.bases:
        candidatas = [c for c in candidatas if c["nombre"] in peticion.bases]
        if not candidatas:
            raise ErrorPeticion("Ninguna de las bases de datos elegidas es de LIBRA",
                                "Elige en el dashboard una base de datos de LIBRA "
                                "configurada en Pulse.", 404)
    if not candidatas:
        raise ErrorConfig("No hay bases de datos de LIBRA configuradas en Pulse")
    if len(candidatas) == 1:
        return candidatas[0]
    raise HayQueElegir([c["nombre"] for c in candidatas])


# ── Scripts de sqlplus ───────────────────────────────────────────────────────

def credenciales(conexion, entorno):
    """(usuario, contraseña, url) expandidos y comprobados para CONNECT."""
    if conexion.get("error"):
        raise ErrorConfig("La configuración de Oracle no sirve para el informe",
                          conexion["error"])
    usuario = expandir(conexion.get("username", ""), entorno)
    password = expandir(conexion.get("password", ""), entorno)
    url = expandir(conexion.get("url", ""), entorno)
    nombre = conexion.get("nombre", "")
    if not _RE_USUARIO.match(usuario):
        raise ErrorConfig("Usuario de Oracle no válido",
                          f"Revisa username de «{nombre}» en la configuración de Oracle.")
    if not password or "\n" in password or "\r" in password:
        raise ErrorConfig("Contraseña de Oracle no válida para el informe",
                          f"La contraseña de «{nombre}» está vacía o tiene saltos de línea.")
    if '"' in password:
        raise ErrorConfig("Contraseña de Oracle no válida para el informe",
                          f"La contraseña de «{nombre}» tiene comillas dobles y Oracle no "
                          "admite comillas dobles en una contraseña: cámbiala en la BD y "
                          "en la configuración de Oracle de Pulse.")
    if not _RE_URL.match(url):
        raise ErrorConfig("URL de Oracle no válida",
                          f"Revisa url de «{nombre}» en la configuración de Oracle.")
    return usuario, password, url


def cabecera(conexion, entorno):
    usuario, password, url = credenciales(conexion, entorno)
    # SET DEFINE OFF antes de CONNECT: un & en la contraseña no se sustituye
    return "\n".join([
        "SET ECHO OFF",
        "SET TERMOUT ON",
        "SET FEEDBACK OFF",
        "SET VERIFY OFF",
        "SET HEADING OFF",
        "SET PAGESIZE 0",
        "SET LINESIZE 32767",
        "SET TRIMOUT ON",
        "SET TAB OFF",
        "SET DEFINE OFF",
        "SET SERVEROUTPUT ON SIZE UNLIMITED FORMAT WRAPPED",
        "WHENEVER OSERROR EXIT FAILURE",
        "WHENEVER SQLERROR EXIT FAILURE",
        f'CONNECT {usuario}/"{password}"@{url}',
        "",
    ])


def script_listar(conexion, entorno, inicio_ms, fin_ms):
    """Paso 1: esquema del paquete, desfase, instancia y snapshots alrededor."""
    return cabecera(conexion, entorno) + f"""DECLARE
  TYPE tt_numeros IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
  TYPE tt_horas IS TABLE OF VARCHAR2(19) INDEX BY PLS_INTEGER;
  -- Instantes pedidos (UTC, milisegundos desde 1970)
  c_inicio_ms CONSTANT NUMBER := {int(inicio_ms)};
  c_fin_ms    CONSTANT NUMBER := {int(fin_ms)};
  v_paquetes  NUMBER;
  v_ocupada   NUMBER;
  v_esquema   VARCHAR2(128);
  v_desfase   NUMBER;
  v_instancia NUMBER;
  v_inicio    DATE;
  v_fin       DATE;
  v_sentencia VARCHAR2(1000);
  vt_dbid     tt_numeros;
  vt_snap_id  tt_numeros;
  vt_hora     tt_horas;
  vt_arranque tt_horas;
BEGIN
  -- El paquete solo es visible si el usuario de Pulse tiene EXECUTE sobre él.
  -- Basta con distinguir ninguno, uno o varios: no se cuenta más allá de dos
  SELECT COUNT(*), MAX(o.owner)
    INTO v_paquetes, v_esquema
    FROM all_objects o
   WHERE o.object_name = 'PKG_SP_AWR_REPORT'
     AND o.object_type = 'PACKAGE'
     AND ROWNUM <= 2;
  dbms_output.put_line('META|paquetes|' || TO_CHAR(v_paquetes));
  IF v_paquetes = 1 THEN
    dbms_output.put_line('META|esquema|' || v_esquema);

    -- Un informe cancelado por tiempo sigue corriendo en la BD: no lanzar otro
    SELECT COUNT(*)
      INTO v_ocupada
      FROM v$session ses
     WHERE ses.username = USER
       AND ses.module = 'PULSE_STATSPACK'
       AND ses.status = 'ACTIVE'
       AND ROWNUM = 1;
    dbms_output.put_line('META|ocupada|' || TO_CHAR(v_ocupada));

    -- Los snapshots guardan SYSDATE: hora del servidor de BD, no UTC
    v_desfase := SYSDATE - CAST(SYS_EXTRACT_UTC(SYSTIMESTAMP) AS DATE);
    dbms_output.put_line('META|desfase_s|' || TO_CHAR(ROUND(v_desfase * 86400)));

    SELECT ins.instance_number INTO v_instancia FROM v$instance ins;
    dbms_output.put_line('META|instancia|' || TO_CHAR(v_instancia));

    -- Ventana: dos días a cada lado de lo pedido, en hora de la BD
    v_inicio := TO_DATE('01-01-1970', 'DD-MM-YYYY') + c_inicio_ms / 86400000 + v_desfase - 2;
    v_fin := TO_DATE('01-01-1970', 'DD-MM-YYYY') + c_fin_ms / 86400000 + v_desfase + 2;

    v_sentencia := 'SELECT s.dbid, s.snap_id, TO_CHAR(s.snap_time, ''YYYY-MM-DD HH24:MI:SS''),'
                   || ' TO_CHAR(s.startup_time, ''YYYY-MM-DD HH24:MI:SS'')'
                   || ' FROM TABLE(' || dbms_assert.enquote_name(str => v_esquema, capitalize => FALSE)
                   || '.pkg_sp_awr_report.listar_snapshots(p_dias_atras => :dias)) s'
                   || ' WHERE s.instance_number = :instancia'
                   || ' AND s.snap_time BETWEEN :inicio AND :fin'
                   || ' ORDER BY s.snap_time, s.snap_id';
    EXECUTE IMMEDIATE v_sentencia
      BULK COLLECT INTO vt_dbid, vt_snap_id, vt_hora, vt_arranque
      USING GREATEST(CEIL(SYSDATE - v_inicio), 1), v_instancia, v_inicio, v_fin;
    FOR i IN 1 .. vt_dbid.COUNT LOOP
      dbms_output.put_line('SNAP|' || TO_CHAR(vt_dbid(i)) || '|' || TO_CHAR(vt_snap_id(i))
                           || '|' || vt_hora(i) || '|' || vt_arranque(i));
    END LOOP;
  END IF;
END;
/
EXIT
"""


def script_generar(conexion, entorno, esquema, dbid, instancia, inicial, final):
    """Paso 2: el informe en UTF-8, en trozos base64 y con su longitud al final."""
    if not _RE_ESQUEMA.match(esquema or ""):
        raise ErrorInforme("Esquema de LIBRA no válido", f"Nombre recibido: {esquema!r}.")
    llamada = (f'"{esquema}".pkg_sp_awr_report.generar_informe('
               f"p_dbid => {int(dbid)}, p_instance_nr => {int(instancia)}, "
               f"p_begin_snap => {int(inicial)}, p_end_snap => {int(final)})")
    return cabecera(conexion, entorno) + f"""-- Mismos separadores de miles y decimales que el informe de LIBRA
ALTER SESSION SET NLS_NUMERIC_CHARACTERS = ',.';
DECLARE
  -- Bytes por línea: múltiplo de 3, así cada trozo es base64 sin relleno
  c_trozo   CONSTANT PLS_INTEGER := 4500;
  v_informe CLOB;
  v_blob    BLOB;
  v_destino INTEGER := 1;
  v_origen  INTEGER := 1;
  v_idioma  INTEGER;
  v_aviso   INTEGER;
  v_pos     INTEGER := 1;
  v_total   INTEGER;
BEGIN
  -- Marca la sesión: si sqlplus se cancela, el listado ve que sigue en la BD
  dbms_application_info.set_module(module_name => 'PULSE_STATSPACK', action_name => NULL);
  v_idioma := dbms_lob.default_lang_ctx;
  v_informe := {llamada};
  dbms_lob.createtemporary(lob_loc => v_blob, cache => TRUE);
  dbms_lob.converttoblob(dest_lob => v_blob, src_clob => v_informe,
                         amount => dbms_lob.lobmaxsize, dest_offset => v_destino,
                         src_offset => v_origen, blob_csid => nls_charset_id('AL32UTF8'),
                         lang_context => v_idioma, warning => v_aviso);
  v_total := dbms_lob.getlength(lob_loc => v_blob);
  WHILE v_pos <= v_total LOOP
    dbms_output.put_line('B64|' || REPLACE(REPLACE(utl_raw.cast_to_varchar2(
      utl_encode.base64_encode(dbms_lob.substr(lob_loc => v_blob, amount => c_trozo,
                                               offset => v_pos))), CHR(13)), CHR(10)));
    v_pos := v_pos + c_trozo;
  END LOOP;
  dbms_output.put_line('FIN|' || TO_CHAR(v_total));
  dbms_lob.freetemporary(lob_loc => v_blob);
END;
/
EXIT
"""


# ── Salida de sqlplus ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Snapshot:
    dbid: int
    snap_id: int
    ms: int        # instante UTC en milisegundos
    hora: str      # hora de la BD, DD-MM-YYYY HH24:MI
    arranque: str  # startup_time de la instancia


@dataclass
class Listado:
    paquetes: object
    esquema: object
    desfase_s: object
    instancia: object
    snapshots: list
    ocupada: bool = False  # la BD sigue generando un informe anterior


def parsear_listado(salida):
    """Datos del paso 1. Ignora cualquier línea que no sea META| o SNAP|."""
    meta = {}
    filas = []
    for linea in salida.splitlines():
        partes = linea.strip().split("|")
        if partes[0] == "META" and len(partes) == 3:
            meta[partes[1]] = partes[2]
        elif partes[0] == "SNAP" and len(partes) == 5:
            filas.append(partes[1:])
    desfase = int(meta["desfase_s"]) if "desfase_s" in meta else 0
    snapshots = []
    for dbid, snap_id, hora, arranque in filas:
        local = datetime.strptime(hora, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        snapshots.append(Snapshot(int(dbid), int(snap_id),
                                  int(local.timestamp() - desfase) * 1000,
                                  local.strftime("%d-%m-%Y %H:%M"), arranque))
    return Listado(int(meta["paquetes"]) if "paquetes" in meta else None,
                   meta.get("esquema"),
                   desfase,
                   int(meta["instancia"]) if "instancia" in meta else None,
                   snapshots,
                   meta.get("ocupada", "0") != "0")


def elegir_snapshots(listado, peticion):
    """(inicial, final) del informe, con el mismo criterio que U_BDINFO.

    Punto: final = primer snapshot a la hora pedida o después; inicial = el
    anterior. Rango: inicial = último no posterior al inicio (o el primero);
    final = primero no anterior al fin (o el último)."""
    if not listado.snapshots:
        raise ErrorInforme("No hay snapshots de Statspack alrededor de esa hora",
                           "Comprueba que el job de Statspack está tomando snapshots.", 404)
    # Instancia actual: el dbid de su snapshot más reciente (V$DATABASE no se ve)
    dbid = max(listado.snapshots, key=lambda s: (s.ms, s.snap_id)).dbid
    snaps = sorted((s for s in listado.snapshots if s.dbid == dbid),
                   key=lambda s: (s.ms, s.snap_id))
    if peticion.t is not None:
        posteriores = [s for s in snaps if s.ms >= peticion.t]
        if not posteriores:
            raise ErrorInforme("Todavía no hay un snapshot posterior a esa hora",
                               f"El último snapshot es del {snaps[-1].hora}. Statspack los "
                               "toma periódicamente: vuelve a probar después del próximo.",
                               404)
        final = posteriores[0]
        anteriores = [s for s in snaps if s.snap_id < final.snap_id]
        if not anteriores:
            raise ErrorInforme("No hay un snapshot anterior",
                               f"No hay snapshots de antes del {final.hora} con los que "
                               "comparar.", 404)
        inicial = max(anteriores, key=lambda s: s.snap_id)
    else:
        previos = [s for s in snaps if s.ms <= peticion.desde]
        inicial = previos[-1] if previos else snaps[0]
        posteriores = [s for s in snaps if s.ms >= peticion.hasta]
        final = posteriores[0] if posteriores else snaps[-1]
        if final.snap_id <= inicial.snap_id:
            raise ErrorInforme("No hay dos snapshots en ese rango",
                               "Amplía el rango de tiempo del dashboard.", 404)
    if inicial.arranque != final.arranque:
        raise ErrorInforme("La base de datos se reinició entre los dos snapshots",
                           f"El snapshot del {inicial.hora} y el del {final.hora} son de "
                           "arranques distintos y no se pueden comparar. Elige un rango "
                           "posterior al reinicio.", 409)
    return inicial, final


def decodificar_informe(salida):
    """HTML del paso 2; error si falta la marca final o no cuadra la longitud."""
    trozos = []
    total = None
    try:
        for linea in salida.splitlines():
            linea = linea.strip()
            if linea.startswith("B64|"):
                trozos.append(base64.b64decode(linea[4:], validate=True))
            elif linea.startswith("FIN|"):
                total = int(linea[4:])
    except ValueError:  # incluye binascii.Error y el texto no ASCII
        raise ErrorInforme("El informe llegó incompleto",
                           "La salida de sqlplus llegó dañada. Vuelve a intentarlo.", 502)
    datos = b"".join(trozos)
    if total is None or len(datos) != total:
        raise ErrorInforme("El informe llegó incompleto",
                           "La salida de sqlplus se cortó. Vuelve a intentarlo.", 502)
    return datos


def clasificar_error(salida):
    """Error de la salida de sqlplus en términos de quien usa Pulse."""
    rae = _RE_RAE.search(salida)
    if rae:
        texto, codigo = rae.group(1).strip(), rae.group(3)
        titulo, ayuda = MENSAJES_LIBRA.get(codigo, ("No se pudo generar el informe", ""))
        detalle = texto or titulo
        if ayuda and ayuda not in detalle:
            detalle = f"{detalle}\n{ayuda}"
        return ErrorInforme(titulo, detalle, 409)
    lineas = _RE_ERROR.findall(salida)
    primera = lineas[0].strip() if lineas else ""
    if "ORA-01017" in salida:
        return ErrorAcceso("Pulse no puede entrar en la base de datos",
                           "Usuario o contraseña incorrectos en la configuración de "
                           "Oracle de Pulse (ORA-01017): corrígelos en /config/oracle/. "
                           "Para no bloquear la cuenta con más intentos fallidos, no se "
                           "volverá a intentar hasta que se guarde allí la configuración "
                           "o se reinicie Pulse.", 502)
    if "ORA-28000" in salida:
        return ErrorInforme("La cuenta de Oracle de Pulse está bloqueada", primera, 502)
    if re.search(r"ORA-12\d{3}|TNS-", salida):
        return ErrorInforme("No se pudo conectar con la base de datos", primera, 502)
    detalle = "\n".join(x.strip() for x in lineas[:5]) or salida.strip()[-500:]
    return ErrorInforme("No se pudo generar el informe", detalle, 502)


# ── Servicio HTTP ────────────────────────────────────────────────────────────

Respuesta = namedtuple("Respuesta", "estado cabeceras cuerpo")

# El informe no usa JavaScript: sandbox y sin scripts aunque una SQL del
# informe trajera HTML que el paquete no escapase.
CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"

ESTILO = ("body{font-family:system-ui,'Segoe UI',Arial,sans-serif;max-width:46rem;"
          "margin:3rem auto;padding:0 1rem;color:#1f2937;line-height:1.5}"
          "h1{font-size:1.35rem;color:#0b4a8b}.detalle{white-space:pre-line}"
          "li{margin:.3rem 0}.pie{margin-top:2rem;color:#6b7280;font-size:.85rem}")


def ejecutar_sqlplus(script, timeout):
    """(código de salida, salida) de sqlplus, con el script por stdin."""
    # Sin SQLPATH/ORACLE_PATH ni directorio con login.sql: nada ajeno al script
    entorno = {k: v for k, v in os.environ.items() if k not in ("SQLPATH", "ORACLE_PATH")}
    try:
        r = subprocess.run([SQLPLUS, "-S", "-L", "/nolog"], input=script,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd="/", env=entorno)
    except subprocess.TimeoutExpired:
        raise ErrorInforme("La base de datos tarda demasiado en responder",
                           f"Se canceló tras {timeout} s. Prueba con un rango más corto.",
                           504)
    except OSError as e:
        raise ErrorInforme("No se pudo ejecutar sqlplus", str(e), 500)
    return r.returncode, r.stdout + r.stderr


def _cabeceras(disposicion=None):
    cabeceras = {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
    }
    if disposicion:
        cabeceras["Content-Disposition"] = disposicion
    return cabeceras


def _html(titulo, contenido):
    t = html.escape(titulo)
    return (f'<!DOCTYPE html>\n<html lang="es"><head><meta charset="utf-8">'
            f"<title>{t} · Informe Statspack · Libra Pulse</title>"
            f"<style>{ESTILO}</style></head><body><h1>{t}</h1>{contenido}"
            '<p class="pie">Informe Statspack · Libra Pulse</p></body></html>').encode("utf-8")


def _seguro(nombre):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", nombre)


def _registrar(query, resultado, segundos):
    bd = ",".join(_seguro(v) for v in query.get("var-database", []) + query.get("database", []))
    modo = "punto" if query.get("t") else "rango"
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [statspack] bd={bd or '-'} {modo} "
          f"-> {resultado} ({segundos:.1f} s)", flush=True)


class Servicio:
    """Atiende /statspack/informe. `ejecutar` es sqlplus (inyectable en tests)."""

    def __init__(self, ruta_conexiones, ejecutar=ejecutar_sqlplus, entorno=None,
                 espera=TIMEOUT_GENERAR):
        self.ruta_conexiones = ruta_conexiones
        self.ejecutar = ejecutar
        self.entorno = os.environ if entorno is None else entorno
        self.espera = espera
        # Una sola consulta a la BD a la vez: un informe recorre las STATS$*
        self.cerrojo = threading.Lock()
        self.cache = OrderedDict()
        # Conexiones con usuario o contraseña rechazados: no se reintentan hasta
        # reiniciar (el entorno solo cambia al arrancar, y conexiones.json también
        # al guardar en /config/oracle/, que reinicia este servicio)
        self.sin_acceso = {}

    def atender(self, ruta):
        """Respuesta a un GET (ruta con su query). Nunca lanza excepciones."""
        inicio = time.monotonic()
        partes = urlsplit(ruta)
        query = parse_qs(partes.query, keep_blank_values=True)
        if partes.path.rstrip("/") != RUTA_INFORME:
            return self._pagina(ErrorPeticion("Página no encontrada", "", 404))
        try:
            respuesta, resultado = self._informe(query), "200 informe"
        except HayQueElegir as e:
            respuesta, resultado = self._pagina_elegir(e.nombres, query), "200 elegir"
        except ErrorInforme as e:
            respuesta, resultado = self._pagina(e), f"{e.estado} {e.titulo}"
        except Exception:
            traceback.print_exc()
            respuesta = self._pagina(ErrorInforme(
                "Error interno del informe Statspack",
                "Ver /var/log/supervisor/informe-statspack.err en el contenedor."))
            resultado = "500 error interno"
        _registrar(query, resultado, time.monotonic() - inicio)
        return respuesta

    def _conexiones(self):
        try:
            with open(self.ruta_conexiones, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            raise ErrorConfig("Oracle no está configurado en este Pulse",
                              "Falta la configuración de bases de datos Oracle o no es "
                              "válida: un administrador puede darlas de alta en "
                              "/config/oracle/.")
        except (OSError, ValueError) as e:
            raise ErrorConfig("No se pudo leer la configuración de Oracle", str(e))

    def _informe(self, query):
        peticion = leer_peticion(query)
        conexion = elegir_base(peticion, self._conexiones())
        usuario, password, _ = credenciales(conexion, self.entorno)
        try:
            return self._generar(peticion, conexion, usuario)
        except ErrorInforme as e:
            # Por si algún mensaje de sqlplus llegara a repetir la contraseña
            if len(password) >= 4:
                e.detalle = e.detalle.replace(password, "***")
            raise

    def _generar(self, peticion, conexion, usuario):
        if peticion.t is not None:
            inicio_ms = fin_ms = peticion.t
        else:
            inicio_ms, fin_ms = peticion.desde, peticion.hasta
        if not self.cerrojo.acquire(timeout=self.espera):
            raise ErrorInforme("Se está generando otro informe",
                               "Vuelve a intentarlo en unos segundos.", 503)
        try:
            if conexion["nombre"] in self.sin_acceso:
                raise self.sin_acceso[conexion["nombre"]]
            codigo, salida = self.ejecutar(
                script_listar(conexion, self.entorno, inicio_ms, fin_ms), TIMEOUT_LISTAR)
            listado = parsear_listado(salida)
            if codigo != 0 or listado.paquetes is None:
                raise clasificar_error(salida)
            if listado.paquetes == 0:
                raise ErrorConfig(
                    "El usuario de Pulse no puede ejecutar PKG_SP_AWR_REPORT",
                    f"Falta GRANT EXECUTE ON <esquema de LIBRA>.PKG_SP_AWR_REPORT TO "
                    f"{usuario}. Si el paquete no existe en esa base de datos, su versión "
                    "de LIBRA no tiene el informe Statspack de U_BDINFO.")
            if listado.paquetes > 1:
                raise ErrorConfig("El usuario de Pulse ve PKG_SP_AWR_REPORT en varios esquemas",
                                  "Deja el GRANT EXECUTE solo en el esquema de LIBRA.")
            inicial, final = elegir_snapshots(listado, peticion)
            clave = (conexion["nombre"], listado.esquema, final.dbid, listado.instancia,
                     inicial.snap_id, final.snap_id)
            informe = self.cache.get(clave)
            if informe is None and listado.ocupada:
                raise ErrorInforme("La base de datos sigue generando un informe anterior",
                                   "Un informe que tardó demasiado sigue en marcha en la base "
                                   "de datos. Vuelve a intentarlo en unos minutos.", 503)
            if informe is None:
                codigo, salida = self.ejecutar(
                    script_generar(conexion, self.entorno, listado.esquema, final.dbid,
                                   listado.instancia, inicial.snap_id, final.snap_id),
                    TIMEOUT_GENERAR)
                if codigo != 0 or "FIN|" not in salida:
                    raise clasificar_error(salida)
                informe = decodificar_informe(salida)
                self.cache[clave] = informe
                while len(self.cache) > MAX_CACHE:
                    self.cache.popitem(last=False)
            else:
                self.cache.move_to_end(clave)
        except ErrorAcceso as e:
            self.sin_acceso[conexion["nombre"]] = e
            raise
        finally:
            self.cerrojo.release()
        fichero = f"statspack_{_seguro(conexion['nombre'])}_{final.snap_id}_{inicial.snap_id}.html"
        return Respuesta(200, _cabeceras(f'inline; filename="{fichero}"'), informe)

    def _pagina(self, error):
        detalle = (f'<p class="detalle">{html.escape(error.detalle)}</p>'
                   if error.detalle else "")
        return Respuesta(error.estado, _cabeceras(), _html(error.titulo, detalle))

    def _pagina_elegir(self, nombres, query):
        peticion = leer_peticion(query)
        if peticion.t is not None:
            resto = [("t", peticion.t)]
        else:
            resto = [("from", peticion.desde), ("to", peticion.hasta)]
        enlaces = "".join(
            f'<li><a href="{html.escape(RUTA_INFORME + "?" + urlencode([("var-database", n)] + resto))}">'
            f"{html.escape(n)}</a></li>" for n in nombres)
        return Respuesta(200, _cabeceras(), _html(
            "Elige la base de datos",
            "<p>El dashboard tiene seleccionadas varias bases de datos. ¿De cuál quieres "
            f"el informe Statspack?</p><ul>{enlaces}</ul>"))


def viene_de_nginx(cabeceras):
    """True si la petición trae el secreto de cada arranque (PULSE_SECRETO_INTERNO)
    en X-Pulse-Interno. Solo lo añade nginx, después de comprobar el permiso: una
    petición que Grafana haga por su cuenta a 127.0.0.1:8688 (webhook de un
    Editor, o una redirección) no lo conoce. Sin secreto en el entorno, nada pasa."""
    secreto = os.environ.get("PULSE_SECRETO_INTERNO", "")
    recibido = cabeceras.get("X-Pulse-Interno") or ""
    return bool(secreto) and hmac.compare_digest(recibido.encode("utf-8", "replace"),
                                                 secreto.encode("utf-8"))


def crear_servidor(servicio, host=HOST, puerto=PUERTO):
    """Servidor HTTP (un hilo por petición) que delega en `servicio`."""
    class Manejador(BaseHTTPRequestHandler):
        server_version = "PulseStatspack"
        sys_version = ""

        def do_GET(self):
            if not viene_de_nginx(self.headers):
                cuerpo = "Acceso solo a través de Pulse.\n".encode("utf-8")
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)
                return
            r = servicio.atender(self.path)
            self.send_response(r.estado)
            for clave, valor in r.cabeceras.items():
                self.send_header(clave, valor)
            self.send_header("Content-Length", str(len(r.cuerpo)))
            self.end_headers()
            self.wfile.write(r.cuerpo)

        def log_message(self, formato, *args):
            pass  # el servicio ya registra cada petición, sin datos sensibles

    servidor = ThreadingHTTPServer((host, puerto), Manejador)
    servidor.daemon_threads = True
    return servidor


def main():
    servidor = crear_servidor(Servicio(RUTA_CONEXIONES))
    print(f"[statspack] Escuchando en {HOST}:{PUERTO}", flush=True)
    servidor.serve_forever()


if __name__ == "__main__":
    main()
