# =============================================================================
# Libra Pulse — Prueba de conexión y de grants para el wizard de Oracle
# =============================================================================
# Conecta con python-oracledb (modo thick si existe el Instant Client del
# contenedor), lee versión y contenedor y comprueba que el usuario puede leer
# cada vista que concede docs/oracle/scripts/crear_usuario_pulse.sql.
# =============================================================================
import os
import re

INSTANT_CLIENT = "/opt/oracle/instantclient"

# Objetos de los GRANT SELECT ON del script crear_usuario_pulse.sql.
VISTAS = (
    "sys.v_$instance",
    "sys.v_$sysstat",
    "sys.v_$system_wait_class",
    "sys.v_$event_name",
    "sys.v_$session",
    "sys.v_$process",
    "sys.v_$parameter",
    "sys.v_$osstat",
    "sys.v_$sgainfo",
    "sys.v_$pgastat",
    "sys.v_$sqlstats",
    "sys.v_$sql",
    "sys.v_$diag_alert_ext",
    "sys.dba_tablespace_usage_metrics",
    "sys.dba_tablespaces",
    "sys.dba_temp_free_space",
    "sys.dba_objects",
    "sys.dba_segments",
    "sys.dba_scheduler_job_run_details",
)

# Vistas del dashboard Oracle · Statspack: opcionales. Si faltan, solo se
# quedan vacíos sus paneles: se avisa, pero no cuentan como grants que faltan.
VISTAS_STATSPACK = (
    "sys.v_$system_event",
    "sys.v_$segstat",
    "sys.v_$filestat",
    "sys.v_$tempstat",
    "sys.v_$datafile",
    "sys.v_$tempfile",
    "sys.v_$tablespace",
    "sys.v_$latch",
    "sys.v_$undostat",
    "sys.v_$librarycache",
)

# Tablas de Galileo y LISA del esquema de LIBRA, por el sinónimo privado que
# crea crear_usuario_pulse.sql (como KILL_SESSION_LOG): opcionales. Si faltan,
# solo se queda vacío el dashboard Galileo · Llamadas y LISA: se avisa.
TABLAS_GALILEO_LISA = (
    "galileo_log",
    "lisa_transactions",
    "lisa_function_mapping",
    "lisa_log",
)

# Alertas de LIBRA (dashboard Oracle · Alertas LIBRA): opcionales, como las de
# Statspack. DBA_SCHEDULER_JOBS es de SYS; las tablas ALRT_* son del esquema de
# LIBRA y se leen por el sinónimo privado que crea el script.
VISTAS_ALERTAS = (
    "sys.dba_scheduler_jobs",
)
TABLAS_ALERTAS = (
    "alrt_alertas",
    "alrt_alertas_cola",
    "alrt_alertas_aux",
    "alrt_errores_log",
    "alrt_job",
)

# Nombre de los segmentos LOB (colector segmento_lob): opcional. Sin él, los
# LOB del top de segmentos salen como SYS_LOB...$$.
VISTAS_LOB = (
    "sys.dba_lobs",
)

# Histórico de sesiones cerradas de U_BDBLQ (colector sesion_cerrada):
# KILL_SESSION_LOG del esquema de LIBRA por su sinónimo privado. Opcional.
TABLAS_SESION_CERRADA = (
    "kill_session_log",
)

# Quién lanzó las alertas y las peticiones web (colectores lanzado_alerta y
# lanzado_web): tablas del esquema de LIBRA por su sinónimo privado. Opcionales:
# sin ellas, ¿Qué está penalizando? no dice quién las lanzó.
TABLAS_LANZADO = (
    "alrt_alertas_log",
    "estado_sesion_erp",
    "estado_sesion_programa_erp",
)

# Texto de las SQL que ya no están en memoria (recolector sql-texto): tablas de
# Statspack de PERFSTAT. Opcionales: sin ellas, solo se pierde ese respaldo.
TABLAS_PERFSTAT = (
    "perfstat.stats$sqltext",
    "perfstat.stats$sql_summary",
)

# Informe Statspack de U_BDINFO desde Pulse: EXECUTE sobre PKG_SP_AWR_REPORT
# del esquema de LIBRA. Opcional. Con EXECUTE el paquete se ve en ALL_OBJECTS
# (como lo busca informe_statspack.py); sin él, no.
PAQUETE_INFORME = "PKG_SP_AWR_REPORT"
SQL_PAQUETE_INFORME = ("SELECT COUNT(*) FROM all_objects o"
                       " WHERE o.object_name = '" + PAQUETE_INFORME + "'"
                       " AND o.object_type = 'PACKAGE' AND ROWNUM = 1")

# Objetos que concede crear_usuario_pulse_cdb.sql al usuario C## de CDB$ROOT
# (tipo: cdb). Solo se comprueban esas: el resto no se le concede.
VISTAS_CDB = (
    "sys.v_$instance",
    "sys.v_$process",
    "sys.v_$parameter",
    "sys.v_$osstat",
    "sys.v_$sgainfo",
    "sys.v_$pgastat",
    "sys.v_$latch",  # del dashboard Statspack: si falta, solo se avisa
    "sys.v_$diag_alert_ext",
)

# Códigos que significan "el usuario no ve la vista".
_SIN_ACCESO = ("ORA-00942", "ORA-01031")

_thick_iniciado = False


_ESPECIALES = "*#$@!?-0123456789"


def _es_alfanumerico(c):
    return c == "_" or ("0" <= c <= "9") or ("a" <= c <= "z") or ("A" <= c <= "Z")


def _nombre_shell(s):
    """(nombre, ancho) de lo que sigue a un '$', como getShellName de Go."""
    if s[:1] == "{":
        if len(s) > 2 and s[1] in _ESPECIALES and s[2] == "}":
            return s[1], 3
        for i in range(1, len(s)):
            if s[i] == "}":
                return ("", 2) if i == 1 else (s[1:i], i + 1)
        return "", 1  # sin '}' de cierre: sintaxis no válida
    if s[:1] and s[0] in _ESPECIALES:
        return s[0], 1
    i = 0
    while i < len(s) and _es_alfanumerico(s[i]):
        i += 1
    return s[:i], i


def _expandir(valor, sustituir):
    """os.Expand de Go: ${VAR}, $VAR y especiales; un '$' sin nombre se queda."""
    partes, i, j = [], 0, 0
    while j < len(valor):
        if valor[j] == "$" and j + 1 < len(valor):
            partes.append(valor[i:j])
            nombre, ancho = _nombre_shell(valor[j + 1:])
            if nombre == "" and ancho > 0:
                pass  # sintaxis no válida: Go se come esos caracteres
            elif nombre == "":
                partes.append("$")
            else:
                partes.append(sustituir(nombre))
            j += ancho
            i = j + 1
        j += 1
    return "".join(partes) + valor[i:] if partes else valor


def variables_que_faltan(valor, entorno):
    """Variables que usa valor y no están en el entorno, en orden."""
    faltan = []

    def _sustituir(nombre):
        if nombre != "$" and nombre not in entorno and nombre not in faltan:
            faltan.append(nombre)
        return ""

    _expandir(valor, _sustituir)
    return faltan


# ${NOMBRE} con un nombre válido; $$ va primero para no confundir $${X} (un '$'
# literal seguido de {X}) con una variable.
_VARIABLE_CON_LLAVES = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def mensaje_variables_que_faltan(valor, entorno):
    """Error de «Probar» cuando a la contraseña guardada le faltan variables.
    Solo se nombran si todas están escritas como ${NOMBRE}: con $VAR, lo que
    sigue al '$' puede ser parte de la contraseña («Pa$sw0rd» daría «sw0rd») y
    el mensaje es genérico."""
    faltan = variables_que_faltan(valor, entorno)
    con_llaves = {m.group(1) for m in _VARIABLE_CON_LLAVES.finditer(valor) if m.group(1)}
    base = "La contraseña guardada usa variables de entorno que no existen en el servicio"
    if faltan and all(n in con_llaves for n in faltan):
        return base + ": " + ", ".join(sorted(faltan))
    return base + ". Un '$' que forme parte de la contraseña se escribe '$$' en el fichero."


def expandir_password(valor, entorno):
    """Expande la contraseña tal como está en oracle-databases.yaml, igual que el
    exporter: ${VAR} y $VAR con el entorno y $$ -> $. None si falta alguna."""
    if variables_que_faltan(valor, entorno):
        return None
    return _expandir(valor, lambda nombre: "$" if nombre == "$" else entorno[nombre])


def _iniciar_thick(oracledb):
    """Activa el modo thick una sola vez si está el Instant Client."""
    global _thick_iniciado
    if _thick_iniciado or not os.path.isdir(INSTANT_CLIENT):
        return
    oracledb.init_oracle_client(lib_dir=INSTANT_CLIENT)
    _thick_iniciado = True


def _conectar_con_params(oracledb):
    """Conexión real con el timeout en ConnectParams: en modo thick,
    python-oracledb ignora tcp_connect_timeout si dsn es una cadena simple."""
    def conectar(user, password, dsn, tcp_connect_timeout):
        params = oracledb.ConnectParams(tcp_connect_timeout=tcp_connect_timeout)
        params.parse_connect_string(dsn)
        return oracledb.connect(user=user, password=password, params=params)
    return conectar


def _limpiar(texto, password):
    """Quita la contraseña de un mensaje de error."""
    texto = str(texto)
    return texto.replace(password, "***") if password else texto


def _probar_paquete_informe(cur, r, password):
    """Aviso si el usuario no ve PKG_SP_AWR_REPORT (sin EXECUTE o sin paquete)."""
    try:
        cur.execute(SQL_PAQUETE_INFORME)
        fila = cur.fetchone()
        if not fila or not fila[0]:
            r["avisos"].append(PAQUETE_INFORME + ": sin EXECUTE o sin paquete; "
                               "no se podrá pedir el informe Statspack de U_BDINFO")
    except Exception as e:
        r["avisos"].append(PAQUETE_INFORME + ": " + _limpiar(e, password))


def probar(url, usuario, password, conectar=None, timeout=5, tipo=""):
    """Prueba la conexión y los grants (los del script de PDB o, con tipo "cdb",
    los del script C##). Devuelve ok, version, contenedor, faltan (vistas sin
    acceso), avisos (otros errores de vista) y error."""
    r = {"ok": False, "version": "", "contenedor": "", "faltan": [],
         "avisos": [], "error": ""}
    con = None
    try:
        if conectar is None:
            import oracledb
            _iniciar_thick(oracledb)
            conectar = _conectar_con_params(oracledb)
        con = conectar(user=usuario, password=password, dsn=url,
                       tcp_connect_timeout=timeout)
        r["ok"] = True
        # Que una consulta colgada no bloquee el wizard (milisegundos).
        con.call_timeout = int(timeout * 1000)
        r["version"] = str(con.version)
        cur = con.cursor()
        cur.execute("SELECT SYS_CONTEXT('USERENV','CON_NAME') FROM dual")
        r["contenedor"] = str(cur.fetchone()[0])
        # el usuario C## solo tiene las vistas de su script; las de Statspack,
        # las tablas de Galileo y LISA y las de alertas son de la PDB
        opcionales = (VISTAS_STATSPACK + TABLAS_GALILEO_LISA + VISTAS_ALERTAS + TABLAS_ALERTAS
                      + TABLAS_SESION_CERRADA + TABLAS_PERFSTAT + VISTAS_LOB + TABLAS_LANZADO)
        for vista in (VISTAS_CDB if tipo == "cdb" else VISTAS + opcionales):
            try:
                cur.execute("SELECT 1 FROM " + vista + " WHERE ROWNUM = 1")
                cur.fetchone()
            except Exception as e:
                msg = _limpiar(e, password)
                if not any(c in msg for c in _SIN_ACCESO):
                    r["avisos"].append(vista + ": " + msg)
                elif vista in VISTAS_STATSPACK:
                    r["avisos"].append(vista + ": sin permiso; el dashboard "
                                       "Oracle · Statspack quedará incompleto")
                elif vista in TABLAS_GALILEO_LISA:
                    r["avisos"].append(vista + ": sin permiso o sin sinónimo; el "
                                       "dashboard Galileo · Llamadas y LISA "
                                       "quedará incompleto")
                elif vista in VISTAS_ALERTAS or vista in TABLAS_ALERTAS:
                    r["avisos"].append(vista + ": sin permiso; el dashboard "
                                       "Oracle · Alertas LIBRA quedará incompleto")
                elif vista in VISTAS_LOB:
                    r["avisos"].append(vista + ": sin permiso; los segmentos LOB "
                                       "saldrán como SYS_LOB...$$ en vez de "
                                       "TABLA.COLUMNA")
                elif vista in TABLAS_SESION_CERRADA:
                    r["avisos"].append(vista + ": sin permiso o sin sinónimo; no "
                                       "habrá histórico de sesiones cerradas")
                elif vista in TABLAS_LANZADO:
                    r["avisos"].append(vista + ": sin permiso o sin sinónimo; "
                                       "¿Qué está penalizando? no dirá quién "
                                       "lanzó las alertas y las peticiones web")
                elif vista in TABLAS_PERFSTAT:
                    r["avisos"].append(vista + ": sin permiso o sin Statspack; no "
                                       "habrá texto de las SQL que ya no están "
                                       "en memoria")
                else:
                    r["faltan"].append(vista)
        if tipo != "cdb":
            _probar_paquete_informe(cur, r, password)
    except Exception as e:
        r["error"] = _limpiar(e, password)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return r
