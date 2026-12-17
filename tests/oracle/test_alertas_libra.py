# Alertas de LIBRA (PKALRT / PKALRTJOB): colectores alrt_*, permisos, dashboard
# Oracle · Alertas LIBRA y reglas de aviso.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import re
import tomllib

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
DASH = os.path.join(PROV, "dashboards-oracle", "oracle-alertas-libra.json")
REGLAS = os.path.join(PROV, "alerting", "libra-alertas.yaml")
SCRIPT = os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql")

COLECTORES = {
    "alrt_ejecucion": ["alerta", "tipo", "modo", "grupo"],
    "alrt_cola": ["modo", "grupo"],
    "alrt_errores": ["alerta", "tipo"],
    "alrt_ultima": ["alerta", "tipo"],
    "alrt_motor": [],
    "alrt_sin_job": ["alerta", "tipo"],
}
INTERVALOS = {"alrt_ejecucion": "30s", "alrt_cola": "1m", "alrt_errores": "5m",
              "alrt_ultima": "5m", "alrt_motor": "1m", "alrt_sin_job": "1m"}
TABLAS = ("ALRT_ALERTAS", "ALRT_ALERTAS_COLA", "ALRT_ALERTAS_AUX", "ALRT_ERRORES_LOG", "ALRT_JOB")
# Columnas con datos de la alerta o de quien la lanza: nunca se leen
PRIVADAS = ("descripcion", "asunto_alerta", "texto_alerta", "notificar_", "parametro_", "enviada_por",
            "usuario_libra", "usuario_so", "ordenador_so", "usuario_envio", "procedimiento_ejecutar",
            "error_msg", "pila", "observaciones", "email_pruebas", "texto_licencia")
PROD = 'libra_codigo_instalacion!~"t.*|.*:9.*|"'


def _metricas():
    with open(TOML, "rb") as f:
        return tomllib.load(f)["metric"]


# alrt_motor va en dos [[metric]] (ALRT_JOB y DBA_SCHEDULER_JOBS): cada una
# falla por separado si falta su permiso
PARTES = {"alrt_motor": 2}


def _partes(context):
    encontradas = [m for m in _metricas() if m["context"] == context]
    assert len(encontradas) == PARTES.get(context, 1), context
    return encontradas


def _metrica(context):
    """La [[metric]] del context; si son varias, una que las junta (labels e
    intervalo comunes, metricsdesc y request unidos) para las comprobaciones
    que miran el texto."""
    partes = _partes(context)
    if len(partes) == 1:
        return partes[0]
    assert len({tuple(m.get("labels", [])) for m in partes}) == 1, context
    assert len({m["scrapeinterval"] for m in partes}) == 1, context
    junta = dict(partes[0])
    junta["metricsdesc"] = {k: v for m in partes for k, v in m["metricsdesc"].items()}
    junta["request"] = "\n".join(m["request"] for m in partes)
    return junta


def _json(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    for p in d.get("panels", []):
        yield p
        yield from _paneles(p)


def _reglas():
    with open(REGLAS, encoding="utf-8") as f:
        (grupo,) = yaml.safe_load(f)["groups"]
    return {r["uid"]: r for r in grupo["rules"]}


def _expr(regla):
    return regla["data"][0]["model"]["expr"]


# ── Colectores ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("context", sorted(COLECTORES))
def test_colector_con_sus_labels_e_intervalo(context):
    m = _metrica(context)
    assert m.get("labels", []) == COLECTORES[context]
    assert m["scrapeinterval"] == INTERVALOS[context]


@pytest.mark.parametrize("context", sorted(COLECTORES))
def test_colector_sin_datos_privados(context):
    sql = _metrica(context)["request"].lower()
    for columna in PRIVADAS:
        assert columna not in sql, (context, columna)
    # el id de cola solo para cruzar con V$SESSION o contar, nunca como label
    assert "id_cola_alerta" not in " ".join(COLECTORES[context])


@pytest.mark.parametrize("context", sorted(COLECTORES))
def test_colector_sql_tradicional(context):
    sql = _metrica(context)["request"]
    assert not re.search(r"\bJOIN\b|\bON\b", sql, re.IGNORECASE), context
    assert not re.search(r"SELECT\s+\*", sql, re.IGNORECASE), context
    for fecha in re.findall(r"TO_DATE\([^)]*\)", sql):
        assert "'DD-MM-YYYY'" in fecha, fecha


def test_bloque_propio_y_delimitado():
    texto = open(TOML, encoding="utf-8").read()
    ini = texto.index("# Alertas de LIBRA (PKALRT / PKALRTJOB)")
    fin = texto.index("# Fin del bloque de alertas de LIBRA")
    bloque = texto[ini:fin]
    assert bloque.count("\n[[metric]]") == sum(PARTES.get(c, 1) for c in COLECTORES)
    for context in COLECTORES:
        assert f'context = "{context}"' in bloque
    # no va al final del fichero (otros colectores se añaden detrás)
    assert "[[metric]]" in texto[fin:]


def test_ejecucion_huerfanas_por_client_info_en_una_lectura_de_v_session():
    sql = _metrica("alrt_ejecucion")["request"]
    assert sql.count("v$session") == 1
    assert "REGEXP_LIKE(s.client_info, '^[0-9]+-[0-9]+$')" in sql
    assert "v.client_info(+) = TO_CHAR(c.numero_alerta) || '-' || TO_CHAR(c.id_cola_alerta)" in sql
    assert "c.status = 'EN PROCESO'" in sql
    # agrupada: dos ejecuciones de la misma alerta no repiten serie
    assert "GROUP BY x.alerta, x.tipo, x.modo, x.grupo" in sql
    assert "a.segundos_alerta_x_tiemp_exc" in sql


def test_modo_de_ejecutar_tiempo_real():
    for context in ("alrt_ejecucion", "alrt_cola"):
        assert "DECODE(c.ejecutar_tiempo_real, 'R', 'tiempo_real', 'S', 'job_cola', 'motor') modo" \
            in _metrica(context)["request"]


def test_cola_solo_lo_ejecutable_como_procesar_cola_alertas():
    sql = _metrica("alrt_cola")["request"]
    assert "c.status = 'EN COLA'" in sql
    assert "(c.fecha_ejecucion IS NULL OR c.fecha_ejecucion <= SYSDATE)" in sql


def test_errores_de_la_ultima_hora_con_el_motor_como_alerta_0():
    sql = _metrica("alrt_errores")["request"]
    assert "l.fecha_ejecucion > SYSDATE - 1 / 24" in sql
    assert "DECODE(e.numero_alerta, 0, '-'," in sql


def test_ultima_solo_alertas_activas_que_han_corrido():
    sql = _metrica("alrt_ultima")["request"]
    assert "a.activa <> 'N'" in sql and "x.fecha_ult_ejecucion IS NOT NULL" in sql


def test_motor_siempre_una_fila_y_una_lectura_de_dba_scheduler_jobs():
    tabla, jobs = _partes("alrt_motor")
    assert not tabla.get("ignorezeroresult") and not jobs.get("ignorezeroresult")
    # Review de la parte Oracle: sin el grant de DBA_SCHEDULER_JOBS no se
    # pierden arrancado y parada_pedida (y sin ALRT_JOB, no se pierden los jobs)
    assert set(tabla["metricsdesc"]) == {"arrancado", "parada_pedida"}
    assert set(jobs["metricsdesc"]) == {"jobs_motor", "job_control"}
    assert "dba_scheduler_jobs" not in tabla["request"] and "alrt_job" in tabla["request"]
    assert "alrt_job" not in jobs["request"].lower().replace("'alrt_job'", "")
    assert jobs["request"].count("dba_scheduler_jobs") == 1
    assert "NVL(MAX(DECODE(a.arrancado_job_alertas, 'S', 1, 0)), 0) arrancado" in tabla["request"]
    assert "NVL(MAX(DECODE(a.indicador_parada, 'S', 1, 0)), 0) parada_pedida" in tabla["request"]
    assert r"s.job_name LIKE 'JOB\_ALERTAS%' ESCAPE '\'" in jobs["request"]
    assert "s.job_name = 'JOB_CTRL_ALERTAS'" in jobs["request"]


def test_sin_job_excluye_las_que_no_arrancan_con_el_motor():
    sql = _metrica("alrt_sin_job")["request"]
    assert "a.tarea_programada IN ('T', 'Z')" in sql
    assert "a.activa IN ('S', 'P')" in sql
    assert "NVL(a.rearrancar_tiempo_real, 'N') NOT IN ('B', 'S')" in sql
    assert "j.job_name(+) = 'JOB_ALERTA_' || TO_CHAR(a.numero_alerta)" in sql
    assert sql.count("dba_scheduler_jobs") == 1


# ── Permisos ────────────────────────────────────────────────────────────────

def _script():
    with open(SCRIPT, "rb") as f:
        return f.read().decode("cp1252")


def test_script_concede_dba_scheduler_jobs():
    assert re.search(r"GRANT SELECT ON sys\.dba_scheduler_jobs\s+TO &v_usuario;", _script())


def test_script_concede_las_tablas_alrt_con_sinonimo_privado():
    texto = _script()
    bloque = texto[texto.index("-- Alertas de LIBRA (opcional)"):]
    bloque = bloque[:bloque.index("\r\n/\r\n")]
    for tabla in TABLAS:
        assert f"'{tabla}'" in bloque, tabla
    assert "FROM dba_tables t" in bloque and "t.owner = v_esquema" in bloque
    assert "'CREATE OR REPLACE SYNONYM '" in bloque and "'GRANT SELECT ON '" in bloque
    assert "dbms_assert.schema_name(v_esquema)" in bloque
    assert "EXECUTE IMMEDIATE v_sentencia" in bloque
    assert "MENU_PARAM" not in bloque.upper()


# ── Dashboard ───────────────────────────────────────────────────────────────

def test_dashboard_variables_y_titulo():
    d = _json(DASH)
    assert d["uid"] == "oracle-alertas-libra"
    assert d["title"] == "Oracle · Alertas LIBRA"
    assert [v["name"] for v in d["templating"]["list"]] == ["cdb", "instalacion", "database"]


def test_dashboard_filtra_por_la_bd_elegida():
    for p in _paneles(_json(DASH)):
        for t in p.get("targets", []):
            for sel in re.findall(r"oracledb_\w+\{([^}]*)\}", t["expr"]):
                assert 'database=~"$database"' in sel, t["expr"]


def test_dashboard_paneles_pedidos():
    titulos = {p["title"] for p in _paneles(_json(DASH))}
    assert {"Motor de alertas", "En cola", "Más vieja en cola", "En ejecución", "Huérfanas",
            "Con error (última hora)", "Alertas en ejecución", "Antigüedad de la más vieja en cola",
            "Errores por alerta y tipo (última hora)", "Última ejecución de cada alerta activa"} <= titulos


def test_dashboard_usa_todas_las_metricas():
    exprs = " ".join(t["expr"] for p in _paneles(_json(DASH)) for t in p.get("targets", []))
    for m in _metricas():
        if m["context"] in COLECTORES:
            for columna in m["metricsdesc"]:
                if m["context"] == "alrt_motor" and columna == "arrancado":
                    continue  # informativa: el motor se mide por sus jobs
                assert f"oracledb_{m['context']}_{columna}" in exprs, (m["context"], columna)


def test_dashboard_tablas_en_formato_tabla():
    for p in _paneles(_json(DASH)):
        if p["type"] == "table":
            assert all(t.get("format") == "table" for t in p["targets"]), p["title"]


def test_dashboard_no_muestra_descripciones():
    texto = open(DASH, encoding="utf-8").read().lower()
    assert "descripcion" not in texto


def test_enlazado_desde_inicio_y_resumen():
    inicio = open(os.path.join(PROV, "dashboards-inicio", "pulse-inicio.json"), encoding="utf-8").read()
    assert "(/d/oracle-alertas-libra)" in inicio
    resumen = _json(os.path.join(PROV, "dashboards-oracle", "oracle-resumen.json"))
    assert any(l.get("url") == "/d/oracle-alertas-libra" for l in resumen["links"][3:])


# ── Reglas de aviso ─────────────────────────────────────────────────────────

def test_reglas_en_su_propio_fichero():
    assert set(_reglas()) == {"libra-alerta-umbral", "libra-alerta-huerfana", "libra-alertas-cola",
                              "libra-alertas-motor-parado", "libra-alerta-sin-job", "libra-alerta-errores"}


@pytest.mark.parametrize("uid", sorted(_reglas()))
def test_regla_con_etiquetas_origen_severidad_y_tipo_alerta(uid):
    r = _reglas()[uid]
    assert r["labels"]["origen"] == "libra-alertas"
    assert r["labels"]["severidad"] in ("aviso", "critico")
    # tipo_alerta: el de la alerta (label tipo de la serie, renombrado) o "-" en
    # las del motor y la cola. «tipo» queda para la categoría de enrutado de
    # galileo, lisa y sondas.
    assert "tipo" not in r["labels"]
    e = _expr(r)
    assert r["labels"].get("tipo_alerta") == "-" or (
        re.match(r"max by \([^)]*\btipo_alerta\b", e)
        and e.endswith(', "tipo_alerta", "$1", "tipo", "(.*)"))'))
    assert "$labels.tipo }}" not in json.dumps(r["annotations"], ensure_ascii=False)
    # Conservan cdb, libra_codigo_instalacion y database
    assert re.match(r"max by \(cdb, database, libra_codigo_instalacion\b", e)
    assert r["noDataState"] == "OK"
    assert r["isPaused"] is False


def test_regla_umbral_en_ejecucion_y_en_la_ultima():
    e = _expr(_reglas()["libra-alerta-umbral"])
    assert "oracledb_alrt_ejecucion_segundos - oracledb_alrt_ejecucion_umbral_segundos > 0" in e
    assert "oracledb_alrt_ejecucion_umbral_segundos > 0" in e
    assert "oracledb_alrt_ultima_segundos - oracledb_alrt_ultima_umbral_segundos > 0" in e
    assert "time() - oracledb_alrt_ultima_fecha < 86400" in e


def test_regla_huerfana_5_minutos():
    r = _reglas()["libra-alerta-huerfana"]
    assert "oracledb_alrt_ejecucion_huerfanas" in _expr(r) and r["for"] == "5m"


def test_regla_cola_del_motor_10_minutos():
    r = _reglas()["libra-alertas-cola"]
    assert 'oracledb_alrt_cola_antiguedad_segundos{modo="motor"}' in _expr(r)
    assert r["data"][2]["model"]["conditions"][0]["evaluator"]["params"] == [600]


def test_regla_motor_parado_solo_en_produccion():
    r = _reglas()["libra-alertas-motor-parado"]
    assert PROD in _expr(r) and "oracledb_alrt_motor_jobs_motor" in _expr(r)
    assert r["labels"]["severidad"] == "critico"


def test_regla_sin_job_con_activa_p_solo_en_produccion_y_motor_en_marcha():
    e = _expr(_reglas()["libra-alerta-sin-job"])
    assert "oracledb_alrt_sin_job_activa == 1" in e
    assert f"oracledb_alrt_sin_job_activa_produccion{{{PROD}}} == 1" in e
    assert "(max by (database, libra_codigo_instalacion) (oracledb_alrt_motor_jobs_motor) > 0)" in e


def test_regla_errores_por_alerta():
    e = _expr(_reglas()["libra-alerta-errores"])
    assert "max by (cdb, database, libra_codigo_instalacion, alerta, tipo) (oracledb_alrt_errores_ejecuciones)" in e


@pytest.mark.parametrize("codigo, produccion", [
    ("110", True), ("EDISA01", True), ("", False), ("t110", False), ("110:9", False), ("ab:90x", False),
    ("T110", True),  # pkentorno.es_bbdd_pruebas solo mira la t minúscula
])
def test_criterio_de_produccion_como_es_bbdd_pruebas(codigo, produccion):
    # PromQL ancla las regex enteras, como re.fullmatch
    regex = re.search(r'libra_codigo_instalacion!~"([^"]*)"', PROD).group(1)
    assert (re.fullmatch(regex, codigo) is None) == produccion


def test_reglas_utf8_sin_bom():
    # Sin comprobar CRLF: git lo guarda en LF y así llega a la CI
    with open(REGLAS, "rb") as f:
        b = f.read()
    assert not b.startswith(b"\xef\xbb\xbf")
    b.decode("utf-8")
