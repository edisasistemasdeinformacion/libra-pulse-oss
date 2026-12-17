# «¿Qué está penalizando?»: muestreo de carga por parte de LIBRA (sin
# Diagnostics Pack), lectura de CLIENT_INFO y dashboard oracle-carga.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
# Con PULSE_TEST_ORACLE_DSN=usuario/clave@host:puerto/servicio se prueba además
# la normalización de CLIENT_INFO en una BD real (solo SELECT FROM dual).
import json
import os
import re
import tomllib

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")
DASH = os.path.join(RAIZ, "configs", "grafana", "provisioning")
CARGA = os.path.join(DASH, "dashboards-oracle", "oracle-carga.json")

PROHIBIDAS = ("v$active_session_history", "gv$active_session_history", "dba_hist_")
CON_CLIENT_INFO = ("sesiones_detalle", "sesion_bd", "bloqueo")


def _metricas():
    with open(TOML, "rb") as f:
        return tomllib.load(f)["metric"]


def _metrica(context):
    encontradas = [m for m in _metricas() if m["context"] == context]
    assert len(encontradas) == 1, context
    return encontradas[0]


def _normalizacion(sql, alias="s"):
    """La expresión CASE que normaliza CLIENT_INFO a USUARIO|PROGRAMA."""
    ini = sql.index("CASE WHEN REGEXP_LIKE(" + alias + ".client_info, '^[0-9]+-[0-9]+$')")
    fin = sql.index(" ELSE '|' END", ini) + len(" ELSE '|' END")
    return sql[ini:fin]


def _json(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    for p in d.get("panels", []):
        yield p
        yield from _paneles(p)


def _exprs(d):
    return [t["expr"] for p in _paneles(d) for t in p.get("targets", [])]


# ── Colectores ───────────────────────────────────────────────────────────────

def test_ninguna_consulta_usa_diagnostics_pack():
    for m in _metricas():
        sql = m["request"].lower()
        assert not any(v in sql for v in PROHIBIDAS), m["context"]


def test_sesiones_detalle_lleva_usuario_libra_y_paquetes_top_50():
    m = _metrica("sesiones_detalle")
    assert m["labels"] == ["usuario", "usuario_libra", "programa", "paquete", "paquete_actual",
                           "clase", "evento", "sql_id", "modulo", "origen", "maquina", "usuario_so"]
    assert "scrapeinterval" not in m  # cada 15 s, el intervalo general
    sql = m["request"]
    assert "ROWNUM <= 50" in sql
    assert "s.plsql_entry_object_id objeto" in sql and "s.plsql_object_id objeto_actual" in sql
    assert "FROM dba_objects o WHERE o.object_id = y.objeto)" in sql
    assert "FROM dba_objects o WHERE o.object_id = y.objeto_actual)" in sql


def test_sin_dba_procedures_ni_colector_paralelo():
    # DBA_PROCEDURES con valor correlado se recorre entera (32.700 lecturas por
    # package en cada lectura): solo el paquete, por DBA_OBJECTS
    for m in _metricas():
        assert "dba_procedures" not in m["request"].lower(), m["context"]
    contexts = [m["context"] for m in _metricas()]
    assert "sesiones_plsql" not in contexts and "carga_libra" not in contexts
    script = open(os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql"), encoding="latin-1").read()
    assert "dba_procedures" not in script.lower()


def test_top_sql_atribuye_package_y_tipo_pl_sql():
    m = _metrica("top_sql")
    assert m["labels"] == ["sql_id", "texto", "esquema", "modulo", "tipo", "paquete", "linea", "llamada"]
    sql = m["request"]
    # una sola búsqueda en V$SQL por sql_id para esquema, command_type,
    # program_id y program_line#
    assert "q2.parsing_schema_name || '|' || q2.command_type || '|' || q2.program_id || '|' || q2.program_line#" in sql
    assert "CASE WHEN t.tipo_sentencia = 47" in sql
    assert "DECODE(y.tipo_sentencia, 47, 'PL/SQL', 'SQL') tipo" in sql
    assert "OR (r.n_plsql <= 20 AND r.tipo_sentencia = 47)" in sql
    assert "ROWNUM <= 120" in sql


TIPOS_PLSQL = "o.object_type IN ('PACKAGE BODY', 'PACKAGE', 'PROCEDURE', 'FUNCTION', 'TRIGGER', 'TYPE BODY')"


def test_top_sql_paquete_y_linea_solo_de_objetos_pl_sql():
    # PROGRAM_ID no siempre es un objeto PL/SQL: en DESAENTORNO (un solo
    # contenedor) resuelve también a índices, vistas y tablas, y en desa_latest
    # a segmentos SYS_IL/SYS_LOB. Si no es PL/SQL, paquete y linea van a "-".
    sql = _metrica("top_sql")["request"]
    assert sql.count("FROM dba_objects o WHERE o.object_id = y.programa") == 2
    assert sql.count("FROM dba_objects o WHERE o.object_id = y.programa AND " + TIPOS_PLSQL) == 2
    assert "CASE WHEN EXISTS (SELECT 1 FROM dba_objects o WHERE o.object_id = y.programa AND " + TIPOS_PLSQL + ")" in sql
    assert "THEN TO_CHAR(y.linea)" in sql


def test_sql_texto_sin_cursor_hijo_lo_toma_de_v_sqlstats():
    # Auditoría en LATEST: 8 sql_id salían con texto "-" porque el cursor hijo
    # ya no estaba en V$SQL. V$SQLSTATS conserva el texto; si tampoco, el label
    # dice "Texto no disponible".
    sql = _metrica("sql_texto")["request"]
    assert ("COALESCE((SELECT SUBSTR(q.sql_text, 1, 600) FROM v$sql q WHERE q.sql_id = x.sql_id AND q.child_number = x.hijo), "
            "(SELECT SUBSTR(st.sql_text, 1, 600) FROM v$sqlstats st WHERE st.sql_id = x.sql_id AND ROWNUM = 1)) texto_bd") in sql
    assert ", 'Texto no disponible') texto," in sql


@pytest.mark.parametrize("ruta, titulo", [
    (os.path.join(DASH, "dashboards-oracle", "oracle-sql.json"), "¿Qué SQL penaliza? (rango elegido)"),
    (CARGA, "SQL que más cargan (rango elegido)"),
])
def test_texto_de_la_sql_sin_guiones_ni_duplicados(ruta, titulo):
    panel = next(p for p in _paneles(_json(ruta)) if p.get("title") == titulo)
    m = next(t["expr"] for t in panel["targets"] if t["refId"] == "M")
    # primero el texto de verdad de sql_texto, luego el de top_sql y, si no hay
    # ninguno, "Texto no disponible": una sola fila por sql_id
    assert m.startswith("topk by (sql_id) (1, ")
    assert 'texto!~"-|Texto no disponible"' in m
    assert m.count("or on(sql_id)") == 2
    texto = next(o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Texto (literales como ?)")
    # un solo mapeo de valores en la columna (dos se pisarían)
    assert [p["id"] for p in texto["properties"]].count("mappings") == 1


def test_sql_texto_bloqueador_de_la_misma_instancia():
    # RAC: V$SESSION solo ve la instancia propia; un BLOCKING_SESSION de otra
    # instancia cruzaría con otra sesión que tenga el mismo SID.
    sql = _metrica("sql_texto")["request"]
    assert "AND s.blocking_instance = SYS_CONTEXT('USERENV', 'INSTANCE')" in sql


def test_top_sql_sin_las_sql_del_propio_exporter():
    # Las SQL del usuario de Pulse (PULSE_MON) no entran en el top: en LATEST
    # eran 40 de 95 series. Se quitan antes de clasificar.
    sql = _metrica("top_sql")["request"]
    assert "AND NVL(g.esquema, '-') <> USER) r" in sql
    assert sql.index("<> USER") < sql.index("WHERE (r.n_tiempo <= 20")


def test_top_sql_enmascara_solo_las_filas_finales():
    # Enmascarar los ~1.000 sql_id activos costaba 2,9 s de CPU: el texto viaja
    # en bruto (texto_bd) hasta las 120 filas finales y se enmascara fuera.
    sql = _metrica("top_sql")["request"]
    assert "SUBSTR(MAX(q.sql_text), 1, 600) texto_bd" in sql
    fin = sql.index("AND ROWNUM <= 120) y")
    assert sql.index("REGEXP_REPLACE(r.texto_bd") < fin
    assert sql.index("REGEXP_REPLACE(y.texto_sc") < fin
    interior = sql[sql.index("FROM (SELECT q.sql_id,"):]
    assert "REGEXP_REPLACE(" not in interior


def test_sesion_bd_cruza_frmweb_sid_y_proceso_de_bd():
    m = _metrica("sesion_bd")
    for label in ("sid", "serial", "spid", "proceso_cliente", "puerto_cliente"):
        assert label in m["labels"], label
    sql = m["request"]
    assert "p.spid" in sql and "s.process" in sql and "s.port" in sql and "s.serial#" in sql


@pytest.mark.parametrize("context", ("sesiones_detalle", "sesion_bd"))
def test_muestreo_sin_esquemas_de_oracle_ni_el_exporter(context):
    sql = _metrica(context)["request"]
    assert "NOT EXISTS (SELECT 1 FROM all_users u WHERE u.username = s.username AND u.oracle_maintained = 'Y')" in sql
    assert "NVL(s.client_info, '-') <> 'oracledb_exporter'" in sql


@pytest.mark.parametrize("context", ("sesiones_detalle",))
def test_muestreo_solo_sesiones_de_usuario_activas_y_no_idle(context):
    sql = _metrica(context)["request"]
    assert "s.status = 'ACTIVE'" in sql and "s.type = 'USER'" in sql
    assert "NOT (s.state = 'WAITING' AND s.wait_class = 'Idle')" in sql


def test_client_info_igual_en_todas_las_consultas():
    expr = _normalizacion(_metrica("sesiones_detalle")["request"])
    for context in CON_CLIENT_INFO:
        assert expr in _metrica(context)["request"], context
    # el bloqueador, con el mismo criterio
    assert expr.replace("s.", "b.") in _metrica("bloqueo")["request"]


def test_client_info_formatos_de_pkpantallas():
    expr = _normalizacion(_metrica("sesiones_detalle")["request"])
    assert "'|ALERTA ' || REGEXP_SUBSTR(s.client_info, '^[0-9]+')" in expr
    assert "REGEXP_LIKE(s.module, '^JOB[_ ]ALERTAS')" in expr
    assert "REGEXP_LIKE(s.client_info, '^LIBRA [^|]*[|]')" in expr and "'|MENU LIBRA'" in expr
    assert "s.client_info LIKE 'R:%' THEN SUBSTR(s.client_info, 3)" in expr


def _origen(alias="s", job=False):
    """Quién es una sesión sin programa LIBRA: módulo sin ruta ni @máquina · usuario.
    Con job, sesiones_detalle: los jobs del scheduler, con su nombre (ACTION)."""
    quien = ("CASE WHEN {a}.module = 'DBMS_SCHEDULER' AND {a}.action IS NOT NULL THEN {a}.action "
             "ELSE NVL({a}.module, {a}.program) END" if job else "NVL({a}.module, {a}.program)")
    return ("NVL(SUBSTR(REGEXP_REPLACE(REGEXP_REPLACE(" + quien + ", "
            "'^([/]|[A-Za-z]:[\\])(.*[/\\])?'), '(@| [(]).*$'), 1, 48), '-') || ' · ' || "
            "NVL({a}.username, 'iniciando sesión')").format(a=alias)


def test_programa_sin_libra_sale_con_modulo_y_usuario():
    # Nada de «-» para lo que no es LIBRA: el mismo criterio en todos los colectores
    detalle = _metrica("sesiones_detalle")["request"]
    assert _origen(job=True) + " nombre," in detalle
    assert detalle.count("NVL(REGEXP_SUBSTR(x.ci, '^[^|]*[|]([^|]*)', 1, 1, NULL, 1), x.nombre) programa,") == 1
    assert "1, 1, NULL, 1), '-')" not in detalle
    for context in ("sesion_bd", "bloqueo"):
        assert "1, 1, NULL, 1), " + _origen() + ") programa," in _metrica(context)["request"], context
    # el bloqueador puede no encontrarse (outer join): entonces «-»
    assert "NVL2(b.sid, " + _origen("b") + ", '-')) bloqueador_programa," in _metrica("bloqueo")["request"]


def test_programa_sin_libra_no_anade_series():
    # sale de usuario y modulo, que ya son etiquetas: mismas series que antes
    m = _metrica("sesiones_detalle")
    assert "usuario" in m["labels"] and "modulo" in m["labels"]


@pytest.mark.parametrize("context", ("sesiones_detalle", "sesiones_activas", "sesion_bd"))
def test_sin_el_exporter_mientras_inicia_sesion(context):
    # recién conectado todavía no ha puesto CLIENT_INFO
    assert "AND NVL(s.module, '-') NOT LIKE 'oracledb_exporter@%'" in _metrica(context)["request"]


ORIGENES = [
    ("sqlplus@srvoracle19c-1 (TNS V1-V3)", "sqlplus", "LIBRA", "sqlplus · LIBRA"),
    ("frmcmp_batch@EDISA-DESA-SRVWL14C-1 (TNS V1-V3)", None, "LIBRA", "frmcmp_batch · LIBRA"),
    ("JDBC Thin Client", "JDBC Thin Client", "VERSIONALU", "JDBC Thin Client · VERSIONALU"),
    ("JDBC Thin Client", "JDBC Thin Client", None, "JDBC Thin Client · iniciando sesión"),
    ("C:\\Program Files\\Python314\\python.exe", None, "LIBRA", "python.exe · LIBRA"),
    ("/usr/local/bin/python3.12", None, "LIBRA", "python3.12 · LIBRA"),
    ("V1/B2X/LOVS", None, "B2B_LISA", "V1/B2X/LOVS · B2B_LISA"),
    (None, "oracle@srvoracle19c-1 (J000)", "LIBRA", "oracle · LIBRA"),
    (None, None, "LIBRA", "- · LIBRA"),
]


@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("modulo, programa, usuario, esperado", ORIGENES)
def test_origen_en_oracle(modulo, programa, usuario, esperado):
    oracledb = pytest.importorskip("oracledb")
    sql = ("SELECT " + _origen() + " FROM (SELECT CAST(:modulo AS VARCHAR2(64)) module, "
           "CAST(:programa AS VARCHAR2(84)) program, CAST(:usuario AS VARCHAR2(128)) username FROM dual) s")
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        fila = con.cursor().execute(sql, modulo=modulo, programa=programa, usuario=usuario).fetchone()
    assert fila[0] == esperado


def test_ya_no_quedan_lecturas_viejas_de_client_info():
    texto = open(TOML, encoding="utf-8").read()
    assert "REGEXP_SUBSTR(s.client_info, '[^|]+', 1, 2)" not in texto
    assert "REGEXP_SUBSTR(b.client_info, '[^|]+', 1, 2)" not in texto


@pytest.mark.parametrize("context", ("sesiones_detalle", "sesion_bd", "bloqueo", "top_sql"))
def test_sql_tradicional_de_edisa(context):
    sql = _metrica(context)["request"]
    assert not re.search(r"\bJOIN\b|\bON\b", sql, re.IGNORECASE), context
    assert not re.search(r"SELECT\s+\*", sql, re.IGNORECASE), context


CASOS = [
    ("LIBRA 9.1.2 (S)|PEPE|123", "MENU_MDI_TABS_ADF", "PEPE", "MENU LIBRA"),
    ("LIBRA v6.2.3.6.5.2|ANA|9", "MENU_MDI_TABS_ADF", "ANA", "MENU LIBRA"),
    ("R:ANA|FACTURA", "FACTURA_RPT", "ANA", "FACTURA"),
    ("EDISA|MMENUS|99", "MANTENIMIENTO_DE_MENUS", "EDISA", "MMENUS"),
    ("EDISA|RCT.TESTGI", "python", "EDISA", "RCT.TESTGI"),
    ("EDISA|", "python", "EDISA", "-"),
    ("|ALBARAN|5", "x", "-", "ALBARAN"),
    ("12-345", "JOB_ALERTAS", "-", "ALERTA 12"),
    ("12-345", "JOB_ALERTAS_GR_2", "-", "ALERTA 12"),
    ("7-1", "JOB ALERTAS: 3", "-", "ALERTA 7"),
    ("12-345", "OTRA_COSA", "-", "-"),
    (None, "SQL*Plus", "-", "-"),
]


@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("client_info, modulo, usuario, programa", CASOS)
def test_client_info_en_oracle(client_info, modulo, usuario, programa):
    oracledb = pytest.importorskip("oracledb")
    expr = _normalizacion(_metrica("sesiones_detalle")["request"])
    sql = ("SELECT NVL(REGEXP_SUBSTR(x.ci, '^[^|]*'), '-'), "
           "NVL(REGEXP_SUBSTR(x.ci, '^[^|]*[|]([^|]*)', 1, 1, NULL, 1), '-') "
           "FROM (SELECT " + expr + " ci FROM (SELECT :ci client_info, :modulo module FROM dual) s) x")
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        fila = con.cursor().execute(sql, ci=client_info, modulo=modulo).fetchone()
    assert fila == (usuario, programa)


def _llamada(sql):
    """Expresión del label llamada (PAQUETE.PROCEDIMIENTO sacado del texto)."""
    i = sql.index("CASE WHEN t.tipo_sentencia = 47")
    return sql[i:sql.index(" llamada,", i)]


LLAMADAS = [
    ("BEGIN pk_erp_backend.caller(:1, :2); END;", "PK_ERP_BACKEND.CALLER"),
    ("begin :r := PKPANTALLAS.get_menu_param('X'); end;", "PKPANTALLAS.GET_MENU_PARAM"),
    ('BEGIN "LIBRA"."PKALRT".lanza(:a); END;', 'LIBRA.PKALRT.LANZA'),
    ("DECLARE v NUMBER; BEGIN v := 1; pk_email.envia(v); END;", "PK_EMAIL.ENVIA"),
    ("DECLARE v NUMBER; BEGIN v := 1; END;", "-"),
]


@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("texto, llamada", LLAMADAS)
def test_llamada_plsql_en_oracle(texto, llamada):
    oracledb = pytest.importorskip("oracledb")
    sql = "SELECT " + _llamada(_metrica("top_sql")["request"]) + " FROM (SELECT 47 tipo_sentencia, :texto texto FROM dual) t"
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        assert con.cursor().execute(sql, texto=texto).fetchone()[0] == llamada


# ── Dashboard ───────────────────────────────────────────────────────────────

def test_dashboard_carga_variables_y_metricas():
    d = _json(CARGA)
    assert d["uid"] == "oracle-carga"
    assert d["title"] == "Oracle · ¿Qué está penalizando?"
    nombres = [v["name"] for v in d["templating"]["list"]]
    assert nombres[:3] == ["cdb", "instalacion", "database"]
    assert {"usuario_libra", "programa", "paquete", "sql_id"} <= set(nombres)
    exprs = " ".join(_exprs(d))
    assert "sesiones_plsql" not in exprs
    for metrica in ("oracledb_sesiones_detalle_sesiones", "oracledb_bloqueo_segundos",
                    "oracledb_sesion_bd_segundos", "oracledb_sql_texto_info", "oracledb_top_sql_segundos"):
        assert metrica in exprs, metrica


def test_dashboard_carga_filtra_por_la_bd_elegida():
    # salvo las de la instancia (CPU del servidor), que se leen una vez por CDB
    for e in _exprs(_json(CARGA)):
        for metrica, sel in re.findall(r"(oracledb_\w+)\{([^}]*)\}", e):
            if metrica.startswith("oracledb_so_"):
                assert 'cdb=~"$cdb"' in sel, e
                continue
            assert 'database=~"$database"' in sel, e


def test_dashboard_carga_variables_de_texto_con_formato_regex():
    # Programas como RCT.TESTGI o packages con $ no deben leerse como regex
    for e in _exprs(_json(CARGA)):
        # sql_id es alfanumérico: el panel reutilizado de Oracle · SQL usa $sql_id
        for var in ("usuario_libra", "programa", "paquete"):
            assert "$" + var + '"' not in e and "${" + var + "}" not in e, e


def test_dashboard_carga_tops_ahora_y_en_el_rango():
    d = _json(CARGA)
    titulos = {p["title"]: p for p in _paneles(d)}
    for t in ("Programas LIBRA", "Packages PL/SQL", "Usuarios LIBRA"):
        exprs = [x["expr"] for x in titulos[t]["targets"]]
        assert any("[$__range]" in e and "* 15" in e for e in exprs), t
        # «Sesiones ahora»: la última muestra, sin rango
        assert any(re.search(r"sum by \(database, \w+\) \(oracledb_\w+\{[^}]*\}\)", e) for e in exprs), t


def test_dashboard_carga_enlaces_de_detalle():
    texto = open(CARGA, encoding="utf-8").read()
    for var in ("programa", "usuario_libra", "paquete", "sql_id"):
        assert "/d/oracle-carga/?" in texto and "&var-" + var + "=" in texto, var
    assert "/d/oracle-sql/?" in texto
    titulos = {p["title"]: p for p in _paneles(_json(CARGA))}
    ren = titulos["Sesiones en la BD"]["transformations"][1]["options"]["renameByName"]
    assert {"sid", "serial", "maquina", "proceso_cliente", "spid", "estado", "Value #A"} <= set(ren)


def test_enlazado_desde_inicio_y_resumen():
    inicio = open(os.path.join(DASH, "dashboards-inicio", "pulse-inicio.json"), encoding="utf-8").read()
    assert "(/d/oracle-carga)" in inicio
    resumen = _json(os.path.join(DASH, "dashboards-oracle", "oracle-resumen.json"))
    assert any(l.get("url") == "/d/oracle-carga" for l in resumen["links"])


def test_dashboard_carga_tablas_en_formato_tabla():
    # Sin format=table, merge no junta las consultas y la tabla sale sin columnas
    for p in _paneles(_json(CARGA)):
        if p["type"] == "table":
            assert all(t.get("format") == "table" for t in p["targets"]), p["title"]


def test_dashboard_carga_reutiliza_el_panel_de_oracle_sql():
    sql = _json(os.path.join(DASH, "dashboards-oracle", "oracle-sql.json"))
    original = next(p for p in sql["panels"] if p.get("title", "").startswith("¿Qué SQL penaliza?"))
    titulos = {p["title"]: p for p in _paneles(_json(CARGA))}
    copia = titulos["SQL que más cargan (rango elegido)"]
    assert [t["expr"] for t in copia["targets"]] == [t["expr"] for t in original["targets"]]
    assert copia["transformations"] == original["transformations"]


def test_dashboard_carga_rankings_de_top_sql():
    titulos = {p["title"]: p for p in _paneles(_json(CARGA))}
    pl = " ".join(t["expr"] for t in titulos["Llamadas PL/SQL con más tiempo"]["targets"])
    assert 'tipo="PL/SQL"' in pl and "sum by (database, llamada)" in pl
    for col in ("segundos", "ejecuciones", "cpu_segundos"):
        assert "oracledb_top_sql_" + col + "{" in pl, col
    pk = " ".join(t["expr"] for t in titulos["Packages que lanzan las SQL con más tiempo"]["targets"])
    assert "sum by (database, paquete, linea)" in pk and 'tipo="SQL"' in pk


def test_tops_por_tiempo_sin_filas_a_cero():
    titulos = {p["title"]: p for p in _paneles(_json(CARGA))}
    for titulo in ("Llamadas PL/SQL con más tiempo", "Packages que lanzan las SQL con más tiempo"):
        for t in titulos[titulo]["targets"]:
            # el topk de cada consulta deja fuera lo que no ha sumado tiempo en el rango
            assert "[$__range])) > 0)" in t["expr"], (titulo, t["refId"])


def test_packages_que_lanzan_sql_agrupa_la_sql_suelta():
    panel = next(p for p in _paneles(_json(CARGA)) if p["title"] == "Packages que lanzan las SQL con más tiempo")
    expr = panel["targets"][0]["expr"]
    assert 'paquete!="-"' not in expr
    assert "increase(oracledb_top_sql_segundos{" in expr
    paquete = next(o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Package")
    mapeos = [p["value"] for p in paquete["properties"] if p["id"] == "mappings"][0]
    assert mapeos[0]["options"]["-"]["text"] == "SQL suelta (sin PL/SQL)"


def test_oracle_sql_muestra_package_y_linea_que_lanza_la_sql():
    sql = _json(os.path.join(DASH, "dashboards-oracle", "oracle-sql.json"))
    panel = next(p for p in sql["panels"] if p.get("title", "").startswith("¿Qué SQL penaliza?"))
    assert any("max by (sql_id, paquete, linea)" in t["expr"] for t in panel["targets"])
    org = panel["transformations"][1]["options"]
    assert org["renameByName"]["paquete"] and org["renameByName"]["linea"] == "Línea"
    assert sorted(org["indexByName"].values()) == list(range(len(org["indexByName"])))


def test_enlazado_desde_oracle_sql():
    sql = _json(os.path.join(DASH, "dashboards-oracle", "oracle-sql.json"))
    assert any(l.get("url") == "/d/oracle-carga" for l in sql["links"][3:])


def test_programas_libra_activas_ahora_y_conectadas():
    titulos = {p["title"]: p for p in _paneles(_json(CARGA))}
    p = titulos["Programas LIBRA"]
    d = next(x["expr"] for x in p["targets"] if x["refId"] == "D")
    assert "count by (database, programa) (oracledb_sesion_bd_segundos{" in d
    renombres = p["transformations"][1]["options"]["renameByName"]
    assert renombres["Value #C"] == "Activas ahora" and renombres["Value #D"] == "Conectadas"
    descripciones = {o["matcher"]["options"]: [x["value"] for x in o["properties"] if x["id"] == "description"]
                     for o in p["fieldConfig"]["overrides"]}
    assert descripciones["Activas ahora"] == [
        "Sesiones trabajando en este instante; una pantalla abierta sin hacer nada no cuenta."]
    assert descripciones["Conectadas"]
    assert "«-» = sesiones sin programa LIBRA" not in p["description"]


def test_ya_no_hay_columnas_sesiones_ahora():
    texto = open(CARGA, encoding="utf-8").read()
    assert "Sesiones ahora" not in texto
    assert texto.count('"Value #C": "Activas ahora"') == 3


@pytest.mark.parametrize("dash", ("oracle-carga.json", "oracle-sql.json"))
def test_programa_libra_que_mas_carga_sin_lo_que_no_es_libra(dash):
    d = _json(os.path.join(DASH, "dashboards-oracle", dash))
    p = next(p for p in _paneles(d) if p.get("title") == "Programa LIBRA que más carga")
    assert 'programa!~"-|.* · .*"' in p["targets"][0]["expr"]


TOPS = {"Programas LIBRA": ("Programa LIBRA", None, "Sin programa identificado"),
        "Packages PL/SQL": ("Package de entrada", "SQL suelta (sin PL/SQL)", "Sin package identificado"),
        "Usuarios LIBRA": ("Usuario LIBRA", "Sin usuario LIBRA (alertas, herramientas, servicios)",
                           "Sin usuario LIBRA identificado")}


def _override(panel, columna):
    return {x["id"]: x["value"] for o in panel["fieldConfig"]["overrides"]
            if o["matcher"]["options"] == columna for x in o["properties"]}


@pytest.mark.parametrize("titulo", sorted(TOPS))
def test_tops_acotados_y_sin_etiquetas_falsas(titulo):
    p = {p["title"]: p for p in _paneles(_json(CARGA))}[titulo]
    # ahora también es un top: sin él salen todas las filas que hay en la BD
    for t in p["targets"]:
        if t["refId"] in ("A", "B", "C", "D"):
            assert t["expr"].startswith(("topk(15, ", "100 * topk(15, ")), (titulo, t["refId"])
    columna, guion, sin_identificar = TOPS[titulo]
    # una celda vacía no es «Sin carga en el rango»: eso es solo para el panel vacío
    assert p["fieldConfig"]["defaults"]["noValue"] == "Sin carga en el rango"
    assert _override(p, columna)["noValue"] == sin_identificar
    # el tiempo es una estimación por muestreo
    assert "cada 15 s" in _override(p, "Tiempo de BD (s)")["description"]
    for nombre in ("Tiempo de BD (s)", "% del rango"):
        assert _override(p, nombre)["noValue"] == "fuera del top 15"
    if guion:
        assert _override(p, columna)["mappings"][0]["options"]["-"]["text"] == guion
        assert "«-»" not in p["description"]


def test_ninguna_celda_con_nombre_vacio_dice_sin_carga():
    # «Sin carga en el rango» es para el panel vacío, no para una celda sin nombre
    for p in _paneles(_json(CARGA)):
        for t in p.get("transformations", []):
            for label, columna in t.get("options", {}).get("renameByName", {}).items():
                if label in ("usuario_libra", "programa", "paquete", "paquete_actual") \
                        and p["fieldConfig"]["defaults"].get("noValue") == "Sin carga en el rango":
                    assert "identificado" in _override(p, columna).get("noValue", ""), (p["title"], columna)


def test_wiki_no_dice_que_fuera_del_top_sea_algo_que_acaba_de_empezar():
    texto = open(os.path.join(RAIZ, "wiki", "10-oracle-que-penaliza.md"), encoding="utf-8").read()
    assert "Sesiones ahora" not in texto and "acaba de empezar" not in texto
    assert "fuera del top 15" in texto


# ── Reglas de la auditoría (16-12-2026): nada de «-» ni celdas vacías ────────

def _por_id():
    return {p["id"]: p for p in _paneles(_json(CARGA))}


def test_todo_panel_con_descripcion_y_texto_sin_datos():
    for p in _paneles(_json(CARGA)):
        if p["type"] != "row":
            assert p.get("description"), p["title"]
            assert p["fieldConfig"]["defaults"].get("noValue"), p["title"]


def test_tablas_sin_guiones_ni_celdas_vacias():
    for p in _paneles(_json(CARGA)):
        if p["type"] != "table":
            continue
        org = next(t for t in p["transformations"] if t["id"] == "organize")["options"]
        for label, columna in org.get("renameByName", {}).items():
            if org.get("excludeByName", {}).get(label):
                continue
            if label == "database":
                continue
            props = _override(p, columna)
            assert props.get("noValue"), (p["title"], columna)
            if not label.startswith("Value") and label not in ("database", "sid", "serial", "bloqueador", "bloqueador_final", "clase", "estado"):
                assert props.get("mappings"), (p["title"], columna)
                assert props["mappings"][0]["options"]["-"]["text"] not in ("", "-"), (p["title"], columna)


def test_package_que_mas_carga_y_serie_sin_package_vacio():
    paneles = _por_id()
    assert 'paquete!~"-|"' in paneles[4]["targets"][0]["expr"]
    assert 'paquete!~"-|"' in paneles[18]["targets"][0]["expr"]


def test_llamadas_plsql_sin_dbms_y_bloque_anonimo():
    p = _por_id()[11]
    for t in p["targets"]:
        assert 'llamada!~"(SYS.)?DBMS_.*"' in t["expr"], t["refId"]
    assert _override(p, "Llamada (PAQUETE.PROCEDIMIENTO)")["mappings"][0]["options"]["-"]["text"] == "Bloque anónimo"


def test_en_que_gasta_el_tiempo_sql_id_sin_guion():
    p = _por_id()[21]
    assert _override(p, "SQL_ID")["mappings"][0]["options"]["-"]["text"] == "Sin SQL en curso (PL/SQL)"


def test_estadisticas_de_la_sql_una_fila_por_sql():
    p = _por_id()[25]
    for t in p["targets"]:
        if t["refId"] == "J":
            # los datos descriptivos, de una sola lectura por SQL
            assert t["expr"].startswith("topk by (database, sql_id) (1, ")
        else:
            assert "texto, tipo, paquete" not in t["expr"], t["refId"]
    org = next(x for x in p["transformations"] if x["id"] == "organize")["options"]
    assert org["excludeByName"]["Value #J"] is True


# ── Origen de la carga ──────────────────────────────────────────────────────

ORIGEN_VALORES = ("LIBRA", "IA", "Herramienta", "Job", "Servicio")


def _clasificacion(sql):
    """El CASE que da la etiqueta origen."""
    ini = sql.index("CASE WHEN REGEXP_SUBSTR(x.ci, '^[^|]*') IS NOT NULL")
    fin = sql.index("END origen", ini) + len("END")
    return sql[ini:fin]


def test_sesiones_detalle_lleva_origen_con_los_cinco_valores():
    m = _metrica("sesiones_detalle")
    assert "origen" in m["labels"]
    case = _clasificacion(m["request"])
    # en este orden: gana el primero que encaja
    posiciones = [case.index("THEN '" + v + "'") if v != "Servicio" else case.index("ELSE 'Servicio'")
                  for v in ORIGEN_VALORES]
    assert posiciones == sorted(posiciones)
    assert "y.origen" in m["request"] and "w.origen" in m["request"]


def test_origen_patrones_documentados():
    case = _clasificacion(_metrica("sesiones_detalle")["request"])
    assert "REGEXP_LIKE(x.programa_so, '(^|[/\\])(frmweb|rwserver)', 'i')" in case
    assert "REGEXP_LIKE(x.cliente, 'claude|gpt|openai|anthropic|copilot|gemini|llm|mcp', 'i')" in case
    assert ("REGEXP_LIKE(x.cliente, 'pl/sql developer|plsqldev|sql developer|sqldeveloper|toad|dbeaver|"
            "sqlplus|sql[*]plus', 'i')") in case
    assert "x.modulo_bd = 'DBMS_SCHEDULER'" in case
    assert "REGEXP_LIKE(x.programa_so, '[(](J[0-9]{3}|Q[0-9A-Z]{3})[)]')" in case
    # la lista se documenta en la wiki de la carga
    wiki = open(os.path.join(RAIZ, "wiki", "10-oracle-que-penaliza.md"), encoding="utf-8").read()
    for patron in ("claude", "copilot", "mcp", "DBeaver", "Toad", "DBMS_SCHEDULER", "frmweb", "rwserver"):
        assert patron in wiki, patron


def test_origen_solo_de_v_session_y_sin_permisos_nuevos():
    sql = _metrica("sesiones_detalle")["request"].lower()
    vistas = set(re.findall(r"\b(?:from|,)\s+([a-z_$]+)\s+[a-z]\b", sql))
    assert vistas <= {"v$session", "dba_objects", "all_users"}, vistas


def test_sesiones_detalle_lleva_maquina_y_usuario_so():
    sql = _metrica("sesiones_detalle")["request"]
    assert "NVL(SUBSTR(s.machine, 1, 64), '-') maquina" in sql
    assert "NVL(SUBSTR(s.osuser, 1, 30), '-') usuario_so" in sql


CLASIFICACION = [
    # client_info, module, program, esperado
    ("ANA|FACTURA", "FACTURA", "frmweb@srv (TNS V1-V3)", "LIBRA"),
    (None, "WEB_BROWSER_BPM_ADF", "frmweb@srv (TNS V1-V3)", "LIBRA"),
    (None, "rwserver", "rwserver.exe", "LIBRA"),
    ("ANA|PK_X.PRUEBA", "python.exe", "python.exe", "LIBRA"),
    (None, "claude-opus-5-5", "sqlplus.exe", "IA"),
    (None, "Claude-Sonnet", "python3.12", "IA"),
    (None, "python.exe", "openai-agent", "IA"),
    (None, "MCP Server", "node", "IA"),
    (None, "SQL*Plus", "sqlplus.exe", "Herramienta"),
    (None, "PL/SQL Developer", "plsqldev.exe", "Herramienta"),
    (None, "DBeaver 24.1", "DBeaver 24.1", "Herramienta"),
    (None, "TOAD background query session", "Toad.exe", "Herramienta"),
    (None, "DBMS_SCHEDULER", "oracle@srv (J001)", "Job"),
    ("12-345", "JOB_ALERTAS", "oracle@srv (J000)", "Job"),
    (None, None, "oracle@srv (Q002)", "Job"),
    (None, "JDBC Thin Client", "JDBC Thin Client", "Servicio"),
    (None, "V1/B2X/LOVS", "java", "Servicio"),
    (None, None, None, "Servicio"),
]


@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("client_info, modulo, programa, esperado", CLASIFICACION)
def test_origen_clasificacion_en_oracle(client_info, modulo, programa, esperado):
    oracledb = pytest.importorskip("oracledb")
    req = _metrica("sesiones_detalle")["request"]
    sql = ("SELECT " + _clasificacion(req) + " FROM (SELECT " + _normalizacion(req) + " ci, "
           "s.module modulo_bd, s.program programa_so, s.module || ' ' || s.program cliente "
           "FROM (SELECT CAST(:ci AS VARCHAR2(64)) client_info, CAST(:modulo AS VARCHAR2(64)) module, "
           "CAST(:programa AS VARCHAR2(84)) program FROM dual) s) x")
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        fila = con.cursor().execute(sql, ci=client_info, modulo=modulo, programa=programa).fetchone()
    assert fila[0] == esperado


# ── Dashboard: cuándo, quién y cómo ─────────────────────────────────────────

def _por_titulo():
    return {p["title"]: p for p in _paneles(_json(CARGA))}


def test_dashboard_variable_origen():
    v = {x["name"]: x for x in _json(CARGA)["templating"]["list"]}["origen"]
    assert v["type"] == "custom" and v["includeAll"] and v["allValue"] == ".*"
    assert v["query"].split(",") == list(ORIGEN_VALORES)
    # toda la carga de sesiones_detalle respeta el origen (salvo la copia literal
    # del panel de Oracle · SQL y el total de Procesos lanzados, cuyos procesos
    # no llevan origen: ver test_procesos_lanzados_porcentaje_sin_filtro_de_origen)
    for p in _paneles(_json(CARGA)):
        if p.get("title") in ("SQL que más cargan (rango elegido)",
                              "Procesos lanzados: quién y desde dónde"):
            continue
        for t in p.get("targets", []):
            for sel in re.findall(r"oracledb_sesiones_detalle_sesiones\{([^}]*)\}", t["expr"]):
                assert 'origen=~"$origen"' in sel, (p["title"], t["expr"])


def test_dashboard_cuando_arriba_con_cpu_y_por_origen():
    d = _json(CARGA)
    t = _por_titulo()
    origen, clase = t["Carga en el tiempo por origen"], t["Carga en el tiempo por tipo de espera"]
    # la gráfica a lo ancho va justo debajo de las cifras
    assert origen["gridPos"]["w"] == 24 and origen["gridPos"]["y"] <= 5
    assert "sum by (origen)" in origen["targets"][0]["expr"]
    for p in (origen, clase):
        assert any('oracledb_so_valor{dato="num_cpus"' in x["expr"] for x in p["targets"]), p["title"]
        assert p["fieldConfig"]["defaults"]["custom"]["stacking"]["mode"] == "normal"
    momento = t["Momento de más carga"]
    assert momento["gridPos"]["y"] == 0
    assert any("@ end()" in x["expr"] for x in momento["targets"])


def test_dashboard_culpables():
    p = _por_titulo()["Culpables: quién ha cargado la BD en el rango"]
    a = p["targets"][0]["expr"]
    for label in ("origen", "usuario_libra", "usuario", "programa", "modulo", "maquina", "usuario_so"):
        assert label in a, label
    ren = p["transformations"][1]["options"]["renameByName"]
    assert {"Tiempo de BD", "% del total", "Pico (hora)"} <= set(ren.values())
    ovs = {o["matcher"]["options"]: {x["id"]: x["value"] for x in o["properties"]} for o in p["fieldConfig"]["overrides"]}
    assert ovs["% del total"]["custom.cellOptions"]["type"] == "color-background"
    for col, var in (("Origen", "origen"), ("Usuario LIBRA", "usuario_libra"), ("Pantalla o programa", "programa")):
        assert "&var-" + var + "=" in ovs[col]["links"][0]["url"], col


def test_dashboard_carga_por_origen_y_top_modulos():
    t = _por_titulo()
    assert "sum by (origen)" in t["Carga por origen"]["targets"][0]["expr"]
    assert "origen, modulo" in t["Top módulos"]["targets"][0]["expr"]


def test_dashboard_como_esperas_sql_y_bloqueos():
    t = _por_titulo()
    assert "sum by (clase)" in t["En qué se le va el tiempo"]["targets"][0]["expr"]
    sql = " ".join(x["expr"] for x in t["Qué hacía: sus SQL, con texto, package y espera"]["targets"])
    assert "oracledb_sql_texto_info" in sql and "oracledb_top_sql_ejecuciones" in sql
    blq = t["Bloqueos de lo elegido en el rango"]["targets"][0]["expr"]
    assert "bloqueador_programa=~" in blq and 'programa=~"${programa:regex}"' in blq


def test_dashboard_carga_descripciones_y_sin_datos():
    for p in _paneles(_json(CARGA)):
        if p["type"] == "row":
            continue
        assert p.get("description", "").strip(), p["title"]
        assert p["fieldConfig"]["defaults"].get("noValue", "").strip(), p["title"]
        for texto in (p["title"], p["description"]):
            assert " - " not in texto and "—" not in texto and "–" not in texto, p["title"]


# ── Quién lanzó: alertas, jobs y pool web ───────────────────────────────────

def test_lanzado_en_colectores_propios_y_sesiones_detalle_sin_tablas_de_libra():
    # si falta un grant opcional, solo falla su colector, no sesiones_detalle
    detalle = _metrica("sesiones_detalle")["request"].lower()
    for tabla in ("alrt_", "estado_sesion", "dba_scheduler"):
        assert tabla not in detalle, tabla
    alerta = _metrica("lanzado_alerta")
    assert alerta["labels"] == ["programa", "usuario", "proceso", "lanzado_por", "lanzado_desde"]
    web = _metrica("lanzado_web")
    assert web["labels"] == ["programa", "usuario", "lanzado_por", "lanzado_desde"]
    for m in (alerta, web):
        assert "scrapeinterval" not in m  # cada 15 s, como sesiones_detalle
        assert m.get("ignorezeroresult") is True


def test_lanzado_alerta_por_la_pk_de_la_cola_y_del_log():
    sql = _metrica("lanzado_alerta")["request"]
    assert "c.id_cola_alerta(+) = x.id_cola" in sql and "l.id_cola_alerta(+) = x.id_cola" in sql
    assert "a.numero_alerta(+) = x.numero" in sql
    assert "SUBSTR(a.descripcion, 1, 60)" in sql
    assert "'Planificada (sin usuario)'" in sql
    assert "'ALERTA ' || x.numero programa" in sql  # la misma clave que sesiones_detalle
    assert "REGEXP_LIKE(s.module, '^JOB[_ ]ALERTAS')" in sql


def test_lanzado_web_por_client_identifier_con_la_clave_de_sesiones_detalle():
    sql = _metrica("lanzado_web")["request"]
    detalle = _metrica("sesiones_detalle")["request"]
    assert "e.id_port_login = x.id_login" in sql
    assert "p.item_clave = 'PROGRAMA$'" in sql and "p.programa_id = x.id_programa" in sql
    assert "REGEXP_LIKE(s.client_identifier, '^[0-9]{1,15}([.].+)?$')" in sql
    # programa y usuario como en sesiones_detalle: el dashboard cruza por ellos
    assert _normalizacion(detalle) in sql
    assert _origen(job=True) + " nombre," in sql


def test_jobs_del_scheduler_con_su_nombre_sin_permisos():
    detalle = _metrica("sesiones_detalle")["request"]
    assert "WHEN s.module = 'DBMS_SCHEDULER' AND s.action IS NOT NULL THEN s.action" in detalle


@pytest.mark.parametrize("context", ("lanzado_alerta", "lanzado_web", "sesiones_activas"))
def test_lanzado_mismo_filtro_que_sesiones_detalle(context):
    sql = _metrica(context)["request"]
    assert "s.status = 'ACTIVE'" in sql and "s.type = 'USER'" in sql
    assert "NOT (s.state = 'WAITING' AND s.wait_class = 'Idle')" in sql
    assert "NOT EXISTS (SELECT 1 FROM all_users u WHERE u.username = s.username AND u.oracle_maintained = 'Y')" in sql
    assert not re.search(r"\bJOIN\b|\bON\b", sql, re.IGNORECASE)


def test_dashboard_lanzado_por_y_desde():
    t = _por_titulo()
    c = t["Culpables: quién ha cargado la BD en el rango"]
    ren = c["transformations"][1]["options"]["renameByName"]
    assert {"Lanzado por", "Desde", "Proceso"} <= set(ren.values())
    e = [x["expr"] for x in c["targets"] if x["refId"] == "E"][0]
    assert "oracledb_lanzado_alerta_sesiones" in e and "oracledb_lanzado_web_sesiones" in e
    assert "group_left(proceso, lanzado_por, lanzado_desde)" in e
    p = t["Procesos lanzados: quién y desde dónde"]
    assert "lanzado_por" in p["targets"][0]["expr"] and "lanzado_desde" in p["targets"][0]["expr"]


def test_procesos_lanzados_porcentaje_sin_filtro_de_origen():
    # lanzado_* no lleva origen: si el total se filtrara por $origen y los
    # procesos no, con origen = IA o Servicio saldría más del 100 %
    p = _por_titulo()["Procesos lanzados: quién y desde dónde"]
    for x in p["targets"]:
        assert "$origen" not in x["expr"], x["refId"]
    b = [x["expr"] for x in p["targets"] if x["refId"] == "B"][0]
    # Denominador: todas las sesiones activas de cada BD (sesiones_activas, sin
    # el tope de 50 de sesiones_detalle y con el mismo filtro que lanzado_*),
    # BD a BD y sin pasar de 100
    assert "scalar(" not in b and "oracledb_sesiones_detalle_sesiones" not in b
    assert b.startswith("clamp_max(100 * topk(20, ") and b.endswith(", 100)")
    assert ("/ on(database) group_left sum by (database) (sum_over_time("
            "oracledb_sesiones_activas_sesiones{") in b
    assert "ROWNUM" not in _metrica("sesiones_activas")["request"]
    assert "El filtro Origen no se aplica a este panel" in p["description"]
