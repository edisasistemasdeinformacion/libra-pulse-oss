#!/usr/bin/env python3
# =============================================================================
# Libra Pulse — Recolector del texto completo de las SQL (sql-texto)
# =============================================================================
# Cada 5 minutos pregunta a Prometheus qué sql_id se han visto en los últimos
# 10 minutos en cada BD y, una vez al día por SQL, lee su texto completo con
# sqlplus: primero de la memoria de Oracle (V$SQLSTATS) y, si ya no está y la
# BD tiene Statspack, de STATS$SQL_SUMMARY + STATS$SQLTEXT. Tapa contraseñas
# y claves y escribe una línea JSON por SQL en
# /data/oracle-exporter/sqltext/sqltext-<bd>.log, que Alloy manda a Loki. El
# propio recolector rota ese fichero (sqltext-<bd>.log.1) al pasar de
# MAX_LOG_BYTES: es su único escritor y lo hace antes de escribir, minutos
# después de la escritura anterior, así que Alloy ya lo ha leído entero.
# Solo biblioteca estándar; conexiones, credenciales y sqlplus son los del
# informe Statspack (informe_statspack.py). Tras ORA-01017 en una BD no se
# reintenta con ella hasta que cambien sus credenciales en conexiones.json.
# Ver docs/superpowers/specs/2026-12-15-pulse-dashboard-statspack-design.md.
# =============================================================================
import base64
import json
import os
import random
import re
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from credenciales_sql import tapar
from informe_statspack import (
    ErrorAcceso, ErrorInforme, cabecera, clasificar_error,
    ejecutar_sqlplus,
)

RUTA_CONEXIONES = os.environ.get("PULSE_SQLTEXTO_CONEXIONES",
                                 "/run/oracle-exporter/conexiones.json")
DIR_SALIDA = os.environ.get("PULSE_SQLTEXTO_DIR", "/data/oracle-exporter/sqltext")
PROMETHEUS = os.environ.get("PULSE_PROMETHEUS", "http://127.0.0.1:9090")
INTERVALO = 300
TIMEOUT_SQLPLUS = 120
MAX_BYTES = 200000          # por debajo del límite de línea de Loki (256 KB)
REINTENTO_S = 3600          # una SQL sin texto se vuelve a pedir como mucho cada hora
MAX_POR_PASADA = 200        # sql_id por BD y pasada (el resto, en la siguiente)
# sql_id por sqlplus: la línea VARIABLE queda en unos 750 caracteres, lejos del
# tope de línea de sqlplus (2.499 hasta la 12.1, 4.999 en la 23) y de los 4.000
# del literal. Un lote que falla no arrastra a los demás.
TAM_LOTE = 50
# Búsquedas en Statspack por BD y pasada, entre todos los lotes (cada una
# recorre STATS$SQL_SUMMARY, sin índice por sql_id: ~0,5 s en DESAENTORNO).
# Los que se quedan sin buscar salen SALTADO y no cuentan como fallo: se
# vuelven a pedir en la siguiente pasada, que va en otro orden (se baraja)
MAX_STATSPACK = 20
# Error que no es timeout (SP2, salida dañada, sqlplus que no arranca): el lote
# espera 10 min, y el doble cada vez que vuelve a fallar, hasta un día
ESPERA_ERROR_S = 600
ESPERA_MAX_S = 86400
MAX_LOG_BYTES = 50 * 1024 * 1024  # sqltext-<bd>.log se rota al pasar de aquí
DIAS_ESTADO = 31            # el estado olvida lo que tenga más de un mes

RE_SQL_ID = re.compile(r"^[0-9a-z]{13}$")

_METRICAS = "oracledb_(top_sql|sesiones_detalle|sesion_bd|bloqueo)_.+"


# ── Qué SQL ──────────────────────────────────────────────────────────────────

def consultar_prometheus(promql, url=PROMETHEUS, timeout=10):
    """Respuesta JSON de /api/v1/query del Prometheus local."""
    datos = urllib.parse.urlencode({"query": promql}).encode("ascii")
    with urllib.request.urlopen(url + "/api/v1/query", data=datos, timeout=timeout) as r:
        return json.load(r)


def _cadena_promql(valor):
    return '"' + valor.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sql_ids_recientes(consultar, bd):
    """sql_id válidos vistos en los últimos 10 minutos en la BD `bd`."""
    ids = set()
    for label, metricas in (("sql_id", _METRICAS), ("bloqueador_sql_id", "oracledb_bloqueo_.+")):
        promql = (f"group by ({label}) (last_over_time({{__name__=~\"{metricas}\", "
                  f"database={_cadena_promql(bd)}}}[10m]))")
        for serie in consultar(promql)["data"]["result"]:
            valor = serie["metric"].get(label, "")
            if RE_SQL_ID.match(valor):
                ids.add(valor)
    return ids


def pendientes(ids, volcados, fallos, hoy, ahora, esperas=None):
    """Los que no se han volcado hoy ni fallaron hace menos de su espera
    (REINTENTO_S si no se dice otra)."""
    esperas = esperas or {}
    return sorted(i for i in ids
                  if volcados.get(i) != hoy
                  and ahora - fallos.get(i, float("-inf")) >= esperas.get(i, REINTENTO_S))


def espera_siguiente(anterior, base):
    """Espera tras un error: `base` la primera vez y el doble de la anterior
    después, hasta ESPERA_MAX_S."""
    if anterior is None:
        return base
    return min(max(base, anterior * 2), ESPERA_MAX_S)


def lotes(lista, tam=TAM_LOTE):
    return [lista[i:i + tam] for i in range(0, len(lista), tam)]


# ── Script de sqlplus ────────────────────────────────────────────────────────

def script_texto(conexion, entorno, sql_ids, max_statspack=MAX_STATSPACK):
    """Texto de cada sql_id: LEN|id|origen|bytes y TXT|id|<base64> por trozos.
    Como mucho `max_statspack` búsquedas en Statspack; dice cuántas hizo en
    BUSCADOS|n, y SALTADO|id de los que no están en memoria y no se buscaron
    en Statspack porque ya no quedaban búsquedas."""
    if len(sql_ids) > TAM_LOTE:
        raise ValueError(f"más de {TAM_LOTE} sql_id en un mismo sqlplus")
    if not isinstance(max_statspack, int) or not 0 <= max_statspack <= MAX_STATSPACK:
        raise ValueError(f"búsquedas en Statspack no válidas: {max_statspack!r}")
    for i in sql_ids:
        if not RE_SQL_ID.match(i):
            raise ValueError(f"sql_id no válido: {i!r}")
    # La lista va en un bind de sqlplus (VARIABLE ... = valor, sin ir a la BD):
    # el bloque PL/SQL es siempre el mismo y no se parsea en cada pasada.
    # Con TAM_LOTE ids la línea no llega a 750 caracteres
    lista = ",".join(sql_ids)
    return (cabecera(conexion, entorno) + f"VARIABLE v_lista VARCHAR2(4000) = '{lista}'\n"
            + f"VARIABLE v_max_statspack NUMBER = {max_statspack}\n") + """DECLARE
  TYPE tt_ids IS TABLE OF VARCHAR2(13);
  TYPE tt_piezas IS TABLE OF VARCHAR2(64);
  -- Bytes por línea (múltiplo de 3: base64 sin relleno) y tope por SQL
  c_trozo     CONSTANT PLS_INTEGER := 4500;
  c_max_bytes CONSTANT PLS_INTEGER := 202500;
  -- Snapshots de Statspack en los que se busca (STATS$SQL_SUMMARY no tiene
  -- índice por sql_id; su PK empieza por snap_id)
  c_snapshots CONSTANT PLS_INTEGER := 48;
  -- Búsquedas en Statspack que le quedan a la pasada (bind): el resto, en la
  -- siguiente
  v_max_statspack PLS_INTEGER;
  vt_ids      tt_ids := tt_ids();
  v_lista     VARCHAR2(4000);
  v_pos       PLS_INTEGER := 1;
  v_coma      PLS_INTEGER;
  vt_piezas   tt_piezas;
  v_statspack NUMBER;
  v_ocupada   NUMBER;
  v_buscados  PLS_INTEGER := 0;
  v_snap_desde NUMBER;
  v_snap_hasta NUMBER;
  v_texto     CLOB;
  v_hash      NUMBER;
  v_subset    VARCHAR2(31);
  v_sentencia VARCHAR2(600);

  PROCEDURE emitir(p_sql_id IN VARCHAR2, p_origen IN VARCHAR2, p_texto IN CLOB) IS
    v_int_blob    BLOB;
    v_int_destino INTEGER := 1;
    v_int_origen  INTEGER := 1;
    v_int_idioma  INTEGER;
    v_int_aviso   INTEGER;
    v_int_total   INTEGER;
    v_int_pos     INTEGER := 1;
  BEGIN
    v_int_idioma := dbms_lob.default_lang_ctx;
    dbms_lob.createtemporary(lob_loc => v_int_blob, cache => TRUE);
    dbms_lob.converttoblob(dest_lob => v_int_blob, src_clob => p_texto,
                           amount => dbms_lob.lobmaxsize, dest_offset => v_int_destino,
                           src_offset => v_int_origen, blob_csid => nls_charset_id('AL32UTF8'),
                           lang_context => v_int_idioma, warning => v_int_aviso);
    v_int_total := dbms_lob.getlength(lob_loc => v_int_blob);
    dbms_output.put_line('LEN|' || p_sql_id || '|' || p_origen || '|' || TO_CHAR(v_int_total));
    WHILE v_int_pos <= LEAST(v_int_total, c_max_bytes) LOOP
      dbms_output.put_line('TXT|' || p_sql_id || '|' || REPLACE(REPLACE(utl_raw.cast_to_varchar2(
        utl_encode.base64_encode(dbms_lob.substr(lob_loc => v_int_blob, amount => c_trozo,
                                                 offset => v_int_pos))), CHR(13)), CHR(10)));
      v_int_pos := v_int_pos + c_trozo;
    END LOOP;
    dbms_lob.freetemporary(lob_loc => v_int_blob);
  END emitir;
BEGIN
  -- Si sqlplus se cortó en una pasada anterior, su PL/SQL sigue en la BD:
  -- no se lanza otro encima (se mira antes de marcar esta sesión)
  SELECT COUNT(*)
    INTO v_ocupada
    FROM v$session ses
   WHERE ses.username = USER
     AND ses.module = 'PULSE_SQL_TEXTO'
     AND ses.status = 'ACTIVE'
     AND ROWNUM = 1;
  IF v_ocupada > 0 THEN
    dbms_output.put_line('OCUPADA|');
    dbms_output.put_line('FIN|');
    RETURN;
  END IF;
  -- Marca la sesión: si sqlplus se corta, se ve en V$SESSION quién es
  dbms_application_info.set_module(module_name => 'PULSE_SQL_TEXTO', action_name => NULL);
  -- Lista de sql_id separados por comas (bind) a la colección
  v_lista := :v_lista;
  WHILE v_pos <= LENGTH(v_lista) LOOP
    v_coma := INSTR(v_lista, ',', v_pos);
    IF v_coma = 0 THEN
      v_coma := LENGTH(v_lista) + 1;
    END IF;
    vt_ids.EXTEND;
    vt_ids(vt_ids.COUNT) := SUBSTR(v_lista, v_pos, v_coma - v_pos);
    v_pos := v_coma + 1;
  END LOOP;

  -- Statspack de respaldo si se ven las dos tablas (también sin búsquedas
  -- restantes: así se sabe qué sql_id se quedan sin buscar)
  v_max_statspack := :v_max_statspack;
  SELECT COUNT(*)
    INTO v_statspack
    FROM all_tables t
   WHERE t.owner = 'PERFSTAT'
     AND t.table_name IN ('STATS$SQLTEXT', 'STATS$SQL_SUMMARY');
  -- Rango de snapshots solo si a la pasada le quedan búsquedas
  IF v_statspack = 2 AND v_max_statspack > 0 THEN
    -- Rango de snapshots una sola vez (por la PK, que empieza por snap_id),
    -- y en binds: el optimizador conoce los valores
    v_sentencia := 'SELECT MAX(m.snap_id) FROM perfstat.stats$sql_summary m';
    EXECUTE IMMEDIATE v_sentencia INTO v_snap_hasta;
    v_snap_desde := v_snap_hasta - c_snapshots;
  END IF;

  FOR i IN 1 .. vt_ids.COUNT LOOP
    BEGIN
      SELECT q.sql_fulltext
        INTO v_texto
        FROM v$sqlstats q
       WHERE q.sql_id = vt_ids(i)
         AND ROWNUM = 1;
      emitir(p_sql_id => vt_ids(i), p_origen => 'memoria', p_texto => v_texto);
    EXCEPTION
      WHEN NO_DATA_FOUND THEN
        IF v_statspack = 2 AND v_snap_hasta IS NOT NULL AND v_buscados < v_max_statspack THEN
          v_buscados := v_buscados + 1;
          BEGIN
            -- Tablas de PERFSTAT en SQL dinámico: pueden no existir al compilar
            v_sentencia := 'SELECT x.old_hash_value, x.text_subset'
                           || ' FROM (SELECT s.old_hash_value, s.text_subset'
                           || ' FROM perfstat.stats$sql_summary s'
                           || ' WHERE s.snap_id BETWEEN :desde AND :hasta'
                           || ' AND s.sql_id = :id'
                           || ' ORDER BY s.snap_id DESC) x'
                           || ' WHERE ROWNUM = 1';
            EXECUTE IMMEDIATE v_sentencia INTO v_hash, v_subset USING v_snap_desde, v_snap_hasta, vt_ids(i);
            v_sentencia := 'SELECT t.sql_text FROM perfstat.stats$sqltext t'
                           || ' WHERE t.old_hash_value = :hash AND t.text_subset = :subset'
                           || ' ORDER BY t.piece';
            EXECUTE IMMEDIATE v_sentencia BULK COLLECT INTO vt_piezas USING v_hash, v_subset;
            IF vt_piezas.COUNT > 0 THEN
              dbms_lob.createtemporary(lob_loc => v_texto, cache => TRUE);
              FOR j IN 1 .. vt_piezas.COUNT LOOP
                dbms_lob.writeappend(lob_loc => v_texto, amount => LENGTH(vt_piezas(j)),
                                     buffer => vt_piezas(j));
              END LOOP;
              emitir(p_sql_id => vt_ids(i), p_origen => 'statspack', p_texto => v_texto);
              dbms_lob.freetemporary(lob_loc => v_texto);
            END IF;
          EXCEPTION
            WHEN NO_DATA_FOUND THEN
              NULL;  -- tampoco está en Statspack: se reintenta dentro de una hora
          END;
        ELSIF v_statspack = 2 AND v_buscados >= v_max_statspack THEN
          -- Sin búsquedas restantes: no es un fallo, se pide en la siguiente pasada
          dbms_output.put_line('SALTADO|' || vt_ids(i));
        END IF;
    END;
  END LOOP;
  -- Búsquedas hechas en Statspack: se descuentan del presupuesto de la pasada
  dbms_output.put_line('BUSCADOS|' || TO_CHAR(v_buscados));
  dbms_output.put_line('FIN|');
END;
/
EXIT
"""


# ── Salida de sqlplus ────────────────────────────────────────────────────────

def parsear_textos(salida):
    """{sql_id: (origen, texto, longitud en bytes en la BD)}. 502 si llegó dañada."""
    origenes, longitudes, trozos = {}, {}, {}
    fin = False
    try:
        for linea_s in salida.splitlines():
            partes = linea_s.strip().split("|")
            if partes[0] == "LEN" and len(partes) == 4:
                origenes[partes[1]] = partes[2]
                longitudes[partes[1]] = int(partes[3])
                trozos[partes[1]] = []
            elif partes[0] == "TXT" and len(partes) == 3:
                trozos[partes[1]].append(base64.b64decode(partes[2], validate=True))
            elif partes[0] == "FIN":
                fin = True
    except (ValueError, KeyError):
        raise ErrorInforme("El texto de las SQL llegó incompleto",
                           "La salida de sqlplus llegó dañada.", 502)
    if not fin:
        raise ErrorInforme("El texto de las SQL llegó incompleto",
                           "La salida de sqlplus se cortó.", 502)
    # Un trozo puede acabar a mitad de carácter si se cortó en el tope
    return {i: (origenes[i], b"".join(trozos[i]).decode("utf-8", errors="ignore"), longitudes[i])
            for i in origenes}


def parsear_saltados(salida):
    """sql_id que el bloque no buscó en Statspack por falta de búsquedas (SALTADO|id)."""
    saltados = set()
    for linea_s in salida.splitlines():
        partes = linea_s.strip().split("|")
        if partes[0] == "SALTADO" and len(partes) == 2 and RE_SQL_ID.match(partes[1]):
            saltados.add(partes[1])
    return saltados


def parsear_buscados(salida):
    """Búsquedas que hizo el bloque en Statspack (BUSCADOS|n)."""
    for linea_s in salida.splitlines():
        partes = linea_s.strip().split("|")
        if partes[0] == "BUSCADOS" and len(partes) == 2 and partes[1].isdigit():
            return int(partes[1])
    raise ErrorInforme("El texto de las SQL llegó incompleto",
                       "Falta la línea BUSCADOS en la salida de sqlplus.", 502)


# ── Línea para Loki ──────────────────────────────────────────────────────────

def linea(bd, sql_id, origen, texto, longitud, ahora):
    """Línea JSON con el texto tapado y cortado a MAX_BYTES en un límite UTF-8."""
    texto, tapado = tapar(texto)
    datos = texto.encode("utf-8")
    truncado = longitud > MAX_BYTES or len(datos) > MAX_BYTES
    if len(datos) > MAX_BYTES:
        texto = datos[:MAX_BYTES].decode("utf-8", errors="ignore")
    return json.dumps({
        "timestamp": ahora.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "database": bd,
        "sql_id": sql_id,
        "origen": origen,
        "longitud": longitud,
        "truncado": truncado,
        "credenciales_tapadas": tapado,
        "texto": texto,
    }, ensure_ascii=False)


# ── Recolector ───────────────────────────────────────────────────────────────

def _aviso(texto):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [sql-texto] {texto}", flush=True)


class Recolector:
    """Una pasada por BD. `consultar` (Prometheus), `ejecutar` (sqlplus) y
    `reloj` (segundos UTC) son inyectables en tests, y `barajar` (el orden de
    los pendientes en cada pasada) también."""

    def __init__(self, ruta_conexiones=RUTA_CONEXIONES, dir_salida=DIR_SALIDA,
                 consultar=consultar_prometheus, ejecutar=ejecutar_sqlplus, entorno=None,
                 reloj=time.time, barajar=random.shuffle):
        self.ruta_conexiones = ruta_conexiones
        self.dir_salida = dir_salida
        self.consultar = consultar
        self.ejecutar = ejecutar
        self.entorno = os.environ if entorno is None else entorno
        self.reloj = reloj
        self.barajar = barajar
        # BD con usuario o contraseña rechazados: credenciales con las que falló
        self.sin_acceso = {}

    def pasada(self):
        try:
            with open(self.ruta_conexiones, encoding="utf-8") as f:
                conexiones = json.load(f)
        except FileNotFoundError:
            return  # Oracle sin configurar
        except (OSError, ValueError) as e:
            _aviso(f"no se pudo leer {self.ruta_conexiones}: {e}")
            return
        for conexion in conexiones:
            if conexion.get("tipo") == "cdb" or conexion.get("error"):
                continue  # el texto se lee en cada PDB
            try:
                self._base(conexion)
            except Exception:
                traceback.print_exc()  # una BD no tumba a las demás

    def _base(self, conexion):
        nombre = conexion["nombre"]
        huella = (conexion.get("username"), conexion.get("password"), conexion.get("url"))
        if self.sin_acceso.get(nombre) == huella:
            return
        self.sin_acceso.pop(nombre, None)
        try:
            ids = sql_ids_recientes(self.consultar, nombre)
        except (OSError, ValueError, KeyError) as e:
            _aviso(f"{nombre}: Prometheus no responde ({e})")
            return
        ahora_s = self.reloj()
        ahora = datetime.fromtimestamp(ahora_s, timezone.utc)
        hoy = ahora.strftime("%Y-%m-%d")
        estado = self._leer_estado(nombre, ahora)
        lista = pendientes(ids, estado["volcados"], estado["fallos"], hoy, ahora_s,
                           estado["esperas"])
        # Cada pasada en otro orden: las búsquedas en Statspack (MAX_STATSPACK)
        # y el tope de la pasada no se los llevan siempre los mismos
        self.barajar(lista)
        lista = lista[:MAX_POR_PASADA]
        if not lista:
            return
        lineas = []
        # Búsquedas en Statspack que quedan a la pasada, entre todos los lotes
        presupuesto = {"statspack": MAX_STATSPACK}
        try:
            for lote in lotes(lista):
                if not self._lote(conexion, lote, estado, lineas, ahora, ahora_s, hoy,
                                  presupuesto):
                    break
        finally:
            self._escribir(nombre, lineas)
            self._guardar_estado(nombre, estado)

    def _lote(self, conexion, lote, estado, lineas, ahora, ahora_s, hoy, presupuesto=None):
        """Un sqlplus para `lote`. False si no hay que seguir con esta BD.
        Descuenta de `presupuesto` las búsquedas que haga en Statspack."""
        nombre = conexion["nombre"]
        huella = (conexion.get("username"), conexion.get("password"), conexion.get("url"))
        if presupuesto is None:
            presupuesto = {"statspack": MAX_STATSPACK}
        restantes = presupuesto["statspack"]
        try:
            codigo, salida = self.ejecutar(script_texto(conexion, self.entorno, lote, restantes),
                                           TIMEOUT_SQLPLUS)
            if codigo != 0 or "FIN|" not in salida:
                raise clasificar_error(salida)
            if "OCUPADA|" in salida:
                _aviso(f"{nombre}: la pasada anterior aún sigue en la BD; se salta esta.")
                return False
            textos = parsear_textos(salida)
            saltados = parsear_saltados(salida)
            presupuesto["statspack"] = max(0, restantes - parsear_buscados(salida))
        except ErrorAcceso as e:
            self.sin_acceso[nombre] = huella
            _aviso(f"{nombre}: {e.titulo}. No se reintenta hasta que cambien sus credenciales.")
            return False
        except ErrorInforme as e:  # incluye ErrorConfig
            # Timeout: su PL/SQL sigue en la BD y el siguiente lote saldría OCUPADA.
            # Otro error: el lote espera más cada vez y se sigue con los demás.
            # No se sabe cuántas búsquedas hizo: se dan por gastadas las que pudo hacer
            presupuesto["statspack"] = max(0, restantes - len(lote))
            base = REINTENTO_S if e.estado == 504 else ESPERA_ERROR_S
            esperas = [self._marcar_fallo(estado, sql_id, ahora_s, base) for sql_id in lote]
            _aviso(f"{nombre}: {e.titulo}. {e.detalle}".strip()
                   + f" Lote de {len(lote)} SQL; se reintenta dentro de {max(esperas) // 60} min.")
            return e.estado != 504
        for sql_id in lote:
            if sql_id in textos:
                origen, texto, longitud = textos[sql_id]
                lineas.append(linea(nombre, sql_id, origen, texto, longitud, ahora))
                estado["volcados"][sql_id] = hoy
                estado["fallos"].pop(sql_id, None)
                estado["esperas"].pop(sql_id, None)
            elif sql_id in saltados:
                # No se buscó en Statspack: sigue pendiente para la siguiente pasada
                continue
            else:
                # Sin texto (ni en memoria ni en Statspack): no es un error
                estado["fallos"][sql_id] = ahora_s
                estado["esperas"].pop(sql_id, None)
        return True

    @staticmethod
    def _marcar_fallo(estado, sql_id, ahora_s, base):
        espera = espera_siguiente(estado["esperas"].get(sql_id), base)
        estado["fallos"][sql_id] = ahora_s
        estado["esperas"][sql_id] = espera
        return espera

    def _escribir(self, nombre, lineas):
        """Añade las líneas a sqltext-<bd>.log, rotándolo antes si es grande."""
        if not lineas:
            return
        os.makedirs(self.dir_salida, exist_ok=True)
        ruta = os.path.join(self.dir_salida, f"sqltext-{nombre}.log")
        try:
            if os.path.getsize(ruta) > MAX_LOG_BYTES:
                # Renombrar, no truncar: Alloy sigue la ruta y empieza el
                # fichero nuevo desde el principio, sin perder ni repetir líneas
                os.replace(ruta, ruta + ".1")
        except FileNotFoundError:
            pass
        with open(ruta, "a", encoding="utf-8", newline="\n") as f:
            for texto in lineas:
                f.write(texto + "\n")

    def _ruta_estado(self, nombre):
        return os.path.join(self.dir_salida, f"estado-{nombre}.json")

    def _leer_estado(self, nombre, ahora):
        try:
            with open(self._ruta_estado(nombre), encoding="utf-8") as f:
                estado = json.load(f)
        except (OSError, ValueError):
            estado = {}
        limite = (ahora.timestamp() - DIAS_ESTADO * 86400)
        corte = datetime.fromtimestamp(limite, timezone.utc).strftime("%Y-%m-%d")
        volcados = {k: v for k, v in estado.get("volcados", {}).items() if v >= corte}
        fallos = {k: v for k, v in estado.get("fallos", {}).items() if v >= limite}
        esperas = {k: v for k, v in estado.get("esperas", {}).items() if k in fallos}
        return {"volcados": volcados, "fallos": fallos, "esperas": esperas}

    def _guardar_estado(self, nombre, estado):
        ruta = self._ruta_estado(nombre)
        os.makedirs(self.dir_salida, exist_ok=True)
        with open(ruta + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            json.dump(estado, f, ensure_ascii=False)
        os.replace(ruta + ".tmp", ruta)


def main():
    recolector = Recolector()
    _aviso(f"Arrancado: una pasada cada {INTERVALO} s")
    while True:
        inicio = time.monotonic()
        try:
            recolector.pasada()
        except Exception:
            traceback.print_exc()
        time.sleep(max(INTERVALO - (time.monotonic() - inicio), 5))


if __name__ == "__main__":
    main()
