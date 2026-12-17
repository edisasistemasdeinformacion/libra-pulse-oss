# Tests de la prueba de conexión y grants del wizard de Oracle de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from probar_conexion import (  # noqa: E402
    PAQUETE_INFORME, TABLAS_ALERTAS, TABLAS_GALILEO_LISA, TABLAS_PERFSTAT,
    TABLAS_LANZADO, TABLAS_SESION_CERRADA, VISTAS, VISTAS_ALERTAS, VISTAS_CDB, VISTAS_LOB, VISTAS_STATSPACK,
    expandir_password,
    mensaje_variables_que_faltan, probar,
    variables_que_faltan,
)

SCRIPT = os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql")
SCRIPT_CDB = os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse_cdb.sql")


class CursorFalso:
    def __init__(self, conexion):
        self.c = conexion
        self.fila = None

    def execute(self, sql):
        self.c.sentencias.append(sql)
        if "SYS_CONTEXT" in sql.upper():
            self.fila = (self.c.contenedor,)
            return
        m = re.search(r"FROM\s+(\S+)", sql)
        error = self.c.errores.get(m.group(1)) if m else None
        if error:
            raise Exception(error)
        self.fila = self.c.filas.get(m.group(1), (1,)) if m else (1,)

    def fetchone(self):
        return self.fila


class ConexionFalsa:
    def __init__(self, version="19.20.0.0.0", contenedor="DESA_LATEST", errores=None, filas=None):
        self.version = version
        self.contenedor = contenedor
        self.errores = errores or {}
        self.filas = filas or {}
        self.sentencias = []
        self.cerrada = False
        self.call_timeout = 0

    def cursor(self):
        return CursorFalso(self)

    def close(self):
        self.cerrada = True


def _vistas_del_script(script=SCRIPT):
    with open(script, encoding="latin-1") as f:
        texto = f.read()
    texto = re.sub(r"/\*.*?\*/", "", texto, flags=re.S)
    texto = "\n".join(l for l in texto.splitlines() if not l.lstrip().startswith("--"))
    return {v.lower() for v in re.findall(r"GRANT\s+SELECT\s+ON\s+(\S+)\s+TO\b", texto, flags=re.I)
            if "&" not in v}


def test_vistas_coinciden_con_el_script():
    assert (set(VISTAS) | set(VISTAS_STATSPACK) | set(VISTAS_ALERTAS) | set(VISTAS_LOB)
            == _vistas_del_script())
    assert len(VISTAS) == len(set(VISTAS)) == 19
    assert len(VISTAS_STATSPACK) == 10 and not set(VISTAS) & set(VISTAS_STATSPACK)


def test_vistas_del_dashboard_statspack_solo_avisan():
    # Opcionales: sin ellas solo se vacían paneles de Oracle · Statspack
    vista = "sys.v_$latch"
    con = ConexionFalsa(errores={vista: "ORA-00942: la tabla o vista no existe"})
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["faltan"] == []
    assert any(a.startswith(vista) and "Oracle · Statspack" in a for a in r["avisos"])


def test_probar_con_conexion_falsa():
    vista = "sys.dba_segments"
    con = ConexionFalsa(errores={vista: "ORA-00942: la tabla o vista no existe"})
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["ok"] is True
    assert r["version"] == "19.20.0.0.0"
    assert r["contenedor"] == "DESA_LATEST"
    assert r["faltan"] == [vista]
    assert r["avisos"] == []
    assert r["error"] == ""
    assert con.cerrada is True
    assert con.call_timeout == 5000


def test_otros_errores_de_vista_van_a_avisos():
    con = ConexionFalsa(errores={"sys.v_$sql": "ORA-01031: privilegios insuficientes",
                                 "sys.v_$osstat": "ORA-03113: fin de fichero"})
    r = probar("h:1/s", "u", "p", conectar=lambda **kw: con)
    assert r["faltan"] == ["sys.v_$sql"]
    assert len(r["avisos"]) == 1 and "ORA-03113" in r["avisos"][0]


def test_error_no_filtra_password():
    def conectar(**kw):
        raise Exception("ORA-01017: usuario/contraseña secreto no válidos")
    r = probar("h:1/s", "u", "secreto", conectar=conectar)
    assert r["ok"] is False
    assert "secreto" not in r["error"]
    assert "***" in r["error"]
    assert r["faltan"] == []


def test_expandir_password():
    assert expandir_password("${CLAVE}", {"CLAVE": "x"}) == "x"
    assert expandir_password("${NO}", {}) is None
    assert expandir_password("a$$b", {}) == "a$b"
    assert expandir_password("pre${A}-${B}", {"A": "1", "B": "2"}) == "pre1-2"
    assert expandir_password("simple", {}) == "simple"


class _ParametrosFalsos:
    def __init__(self, **kw):
        self.kw = kw
        self.cadena = None

    def parse_connect_string(self, cadena):
        self.cadena = cadena


class _OracledbFalso:
    def __init__(self):
        self.params = None
        self.args = None

    def ConnectParams(self, **kw):
        self.params = _ParametrosFalsos(**kw)
        return self.params

    def connect(self, **kw):
        self.args = kw
        return ConexionFalsa()


def test_el_timeout_llega_a_los_parametros_de_conexion():
    from probar_conexion import _conectar_con_params
    odb = _OracledbFalso()
    url = "host:1521/svc?retry_count=1"
    _conectar_con_params(odb)(user="u", password="p", dsn=url, tcp_connect_timeout=7)
    assert odb.params.kw == {"tcp_connect_timeout": 7}
    assert odb.params.cadena == url
    assert odb.args["params"] is odb.params
    assert odb.args["user"] == "u" and odb.args["password"] == "p"
    assert "dsn" not in odb.args and "tcp_connect_timeout" not in odb.args


def test_vistas_cdb_coinciden_con_el_script_cdb():
    assert set(VISTAS_CDB) == _vistas_del_script(SCRIPT_CDB)
    assert len(VISTAS_CDB) == len(set(VISTAS_CDB)) == 8


def test_probar_cdb_solo_comprueba_las_vistas_de_cdb():
    # A un usuario C## solo se le conceden las 8 vistas de crear_usuario_pulse_cdb.sql:
    # las demás no deben salir como "faltan".
    sin_acceso = {v: "ORA-00942: la tabla o vista no existe" for v in VISTAS if v not in VISTAS_CDB}
    con = ConexionFalsa(contenedor="CDB$ROOT", errores=sin_acceso)
    r = probar("host:1521/cdb", "C##PULSE_MON", "p", conectar=lambda **kw: con, tipo="cdb")
    assert r["ok"] is True and r["faltan"] == [] and r["avisos"] == []
    consultadas = {s.split("FROM ")[1].split()[0] for s in con.sentencias if "SYS_CONTEXT" not in s}
    assert consultadas == set(VISTAS_CDB)


def test_probar_sin_tipo_comprueba_las_vistas_de_pdb():
    con = ConexionFalsa()
    probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, tipo="")
    consultadas = {s.split("FROM ")[1].split()[0] for s in con.sentencias if "SYS_CONTEXT" not in s}
    assert consultadas == (set(VISTAS) | set(VISTAS_STATSPACK) | set(TABLAS_GALILEO_LISA)
                           | set(VISTAS_ALERTAS) | set(TABLAS_ALERTAS) | set(TABLAS_SESION_CERRADA)
                           | set(TABLAS_PERFSTAT) | set(VISTAS_LOB) | set(TABLAS_LANZADO) | {"all_objects"})


def test_alertas_de_libra_solo_avisan():
    # Opcionales: sin ellas solo se vacía Oracle · Alertas LIBRA
    sin_acceso = {v: "ORA-00942: la tabla o vista no existe" for v in VISTAS_ALERTAS + TABLAS_ALERTAS}
    con = ConexionFalsa(errores=sin_acceso)
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["faltan"] == []
    assert len(r["avisos"]) == 6
    assert all("Oracle · Alertas LIBRA" in a for a in r["avisos"])


def test_tablas_de_alertas_por_sinonimo_y_concedidas_en_el_script():
    # Sin esquema: el sinónimo privado que crea el script, como KILL_SESSION_LOG
    assert all("." not in t for t in TABLAS_ALERTAS)
    with open(SCRIPT, encoding="cp1252") as f:
        texto = f.read()
    for tabla in TABLAS_ALERTAS:
        assert "'" + tabla.upper() + "'" in texto, tabla


def test_expandir_password_como_el_exporter():
    # Misma semántica que la expansión de Go del exporter: ${VAR}, $VAR y $$ -> $
    assert expandir_password("a$$$$b", {}) == "a$$b"
    assert expandir_password("$CLAVE", {"CLAVE": "x"}) == "x"
    assert expandir_password("pre$CLAVE-fin", {"CLAVE": "x"}) == "prex-fin"
    assert expandir_password("$NO_EXISTE", {}) is None
    assert expandir_password("fin$", {}) == "fin$"
    assert expandir_password("a$%b", {}) == "a$%b"


def test_variables_que_faltan():
    assert variables_que_faltan("${A}$B$$C${D}", {"D": "1"}) == ["A", "B"]
    assert variables_que_faltan("sin$$variables", {}) == []


def test_mensaje_de_variables_no_muestra_trozos_de_la_contrasena():
    # «Pa$sw0rd» y «abc$123» no son variables para quien los escribió: el
    # mensaje no debe enseñar lo que sigue al '$'.
    for valor, trozo in (("Pa$sw0rd", "sw0rd"), ("abc$123", "1"), ("x${a b}y", "a b")):
        msg = mensaje_variables_que_faltan(valor, {})
        assert trozo not in msg.split("servicio", 1)[1], (valor, msg)
        assert "$$" in msg
    # una variable escrita como ${NOMBRE} sí se nombra
    assert mensaje_variables_que_faltan("pre${CLAVE_X}", {}).endswith(": CLAVE_X")
    # con una de cada, mensaje genérico
    assert "sw0rd" not in mensaje_variables_que_faltan("${CLAVE_X}Pa$sw0rd", {})
    # $${X} es un '$' literal seguido de {X}, no una variable con llaves
    assert "X" not in mensaje_variables_que_faltan("$${X}$X", {}).split("servicio", 1)[1]


# ── Review de la parte Oracle: grants opcionales que no se comprobaban ───────

def test_kill_session_log_y_perfstat_solo_avisan():
    sin_acceso = {v: "ORA-00942: la tabla o vista no existe"
                  for v in TABLAS_SESION_CERRADA + TABLAS_PERFSTAT}
    con = ConexionFalsa(errores=sin_acceso)
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["ok"] is True and r["faltan"] == []
    assert len(r["avisos"]) == 3
    assert any(a.startswith("kill_session_log:") and "sesiones cerradas" in a for a in r["avisos"])
    assert sum(a.startswith("perfstat.stats$") and "Statspack" in a for a in r["avisos"]) == 2


def test_sin_execute_sobre_el_paquete_del_informe_solo_avisa():
    con = ConexionFalsa(filas={"all_objects": (0,)})
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["ok"] is True and r["faltan"] == []
    assert len(r["avisos"]) == 1
    assert r["avisos"][0].startswith(PAQUETE_INFORME + ":") and "U_BDINFO" in r["avisos"][0]


def test_con_execute_sobre_el_paquete_no_avisa():
    con = ConexionFalsa()
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["avisos"] == [] and r["faltan"] == []
    assert any(PAQUETE_INFORME in s and "all_objects" in s for s in con.sentencias)


def test_error_al_buscar_el_paquete_es_un_aviso_sin_password():
    con = ConexionFalsa(errores={"all_objects": "ORA-03113: fin de fichero secreto"})
    r = probar("host:1521/svc", "u", "secreto", conectar=lambda **kw: con, timeout=5)
    assert r["error"] == "" and r["faltan"] == []
    assert r["avisos"] == [PAQUETE_INFORME + ": ORA-03113: fin de fichero ***"]


def test_cdb_no_busca_el_paquete_ni_las_tablas_de_libra():
    con = ConexionFalsa(contenedor="CDB$ROOT")
    probar("host:1521/cdb", "C##PULSE_MON", "p", conectar=lambda **kw: con, tipo="cdb")
    assert not any("all_objects" in s or "kill_session_log" in s or "perfstat" in s
                   for s in con.sentencias)


def test_opcionales_nuevos_estan_en_el_script():
    with open(SCRIPT, encoding="cp1252") as f:
        texto = f.read()
    assert "'KILL_SESSION_LOG'" in texto
    assert "'STATS$SQLTEXT', 'STATS$SQL_SUMMARY'" in texto
    assert "GRANT EXECUTE ON '" in texto and "." + PAQUETE_INFORME + " TO '" in texto


def _bloques_del_script():
    with open(SCRIPT, encoding="cp1252") as f:
        texto = f.read()
    return re.findall(r"^DECLARE\b.*?^/\s*$", texto, flags=re.S | re.M)


def test_grants_sobre_el_esquema_de_libra_comprueban_antes_que_exista_el_objeto():
    # Con WHENEVER SQLERROR EXIT, un GRANT sobre una tabla que no existe
    # (ORA-44002 en DBMS_ASSERT) corta el script: cada bloque que concede algo
    # del esquema de LIBRA lo busca antes en el diccionario.
    bloques = [b for b in _bloques_del_script() if "&v_esquema" in b and "GRANT" in b]
    assert len(bloques) == 5  # KILL_SESSION_LOG, alertas, quién lanzó, PKG_SP_AWR_REPORT, Galileo/LISA
    for b in bloques:
        assert re.search(r"FROM\s+dba_(tables|objects)\s", b), b[:200]
    kill = [b for b in bloques if "KILL_SESSION_LOG" in b]
    assert len(kill) == 1
    assert re.search(r"FOR\s+r_tabla\s+IN\s+\(SELECT\s+t\.table_name\s+FROM\s+dba_tables\s+t", kill[0])
    assert "sql_object_name" not in kill[0]


def test_tablas_de_quien_lanzo_solo_avisan_y_estan_en_el_script():
    sin_acceso = {v: "ORA-00942: la tabla o vista no existe" for v in TABLAS_LANZADO}
    con = ConexionFalsa(errores=sin_acceso)
    r = probar("host:1521/svc", "u", "p", conectar=lambda **kw: con, timeout=5)
    assert r["ok"] is True and r["faltan"] == []
    assert len(r["avisos"]) == 3
    assert all("quién" in a for a in r["avisos"])
    with open(SCRIPT, encoding="cp1252") as f:
        texto = f.read()
    for tabla in TABLAS_LANZADO:
        assert "." not in tabla and "'" + tabla.upper() + "'" in texto, tabla
