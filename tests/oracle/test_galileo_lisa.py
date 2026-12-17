# Galileo y LISA: colectores galileo_llamadas, lisa_peticiones y lisa_log,
# grants opcionales, dashboard «Galileo · Llamadas y LISA» y reglas de aviso.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
# Con PULSE_TEST_ORACLE_DSN=usuario/clave@host:puerto/servicio (un usuario con
# las tablas de Galileo y LISA a mano) se ejecutan además los tres colectores en
# una BD real (solo SELECT).
import json
import os
import re
import sys
import tomllib

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from probar_conexion import TABLAS_GALILEO_LISA, probar  # noqa: E402

TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")
SCRIPT = os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql")
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
DASH = os.path.join(PROV, "dashboards", "galileo-llamadas-lisa.json")
ALERTAS = os.path.join(PROV, "alerting", "galileo-lisa-alertas.yaml")

CONTEXTS = ("galileo_llamadas", "galileo_contador", "lisa_peticiones", "lisa_log")
TABLAS = {"GALILEO_LOG", "LISA_TRANSACTIONS", "LISA_FUNCTION_MAPPING", "LISA_LOG"}

# Columnas con contenido de los mensajes o con el usuario: nunca se leen
PROHIBIDAS = ("url", "headers_peticion", "headers_respuesta", "peticion_clob", "peticion_blob",
              "respuesta_clob", "respuesta_blob", "reason_phrase", "usuario_libra", "usuario_so",
              "ordenador_so", "userid", "parameter", "result", "trace", "message", "client_ip_address",
              "ticket", "ip")


def _metricas():
    with open(TOML, "rb") as f:
        return tomllib.load(f)["metric"]


def _metrica(context):
    encontradas = [m for m in _metricas() if m["context"] == context]
    assert len(encontradas) == 1, context
    return encontradas[0]


def _sin_comentarios(sql):
    return re.sub(r"--[^\n]*", "", sql)


def _nombres_de_metricas():
    nombres = set()
    for m in _metricas():
        for col in m["metricsdesc"]:
            nombres.add(f"oracledb_{m['context']}_{col}")
    return nombres


# ── Colectores ───────────────────────────────────────────────────────────────

def test_colectores_con_etiquetas_acotadas_y_sin_usuario():
    assert _metrica("galileo_llamadas")["labels"] == ["dispositivo", "programa", "gal_proxy", "resultado"]
    assert _metrica("lisa_peticiones")["labels"] == ["funcion", "error", "tipo"]
    assert _metrica("lisa_log")["labels"] == ["operacion", "prioridad"]
    for c in CONTEXTS:
        assert not {"usuario", "usuario_libra", "userid"} & set(_metrica(c)["labels"]), c


def test_columnas_publicadas():
    assert set(_metrica("galileo_llamadas")["metricsdesc"]) == {"llamadas", "segundos"}
    assert set(_metrica("lisa_peticiones")["metricsdesc"]) == {
        "peticiones", "sin_respuesta", "segundos", "segundos_bd", "segundos_fuera_bd"}
    assert set(_metrica("lisa_log")["metricsdesc"]) == {"errores"}


@pytest.mark.parametrize("context,intervalo", [("galileo_llamadas", "1m"), ("lisa_peticiones", "5m"),
                                               ("lisa_log", "5m")])
def test_intervalo_timeout_y_sin_error_si_no_hay_filas(context, intervalo):
    m = _metrica(context)
    assert m["scrapeinterval"] == intervalo
    assert m["querytimeout"] == "10s"
    assert m["ignorezeroresult"] is True


@pytest.mark.parametrize("context", CONTEXTS)
def test_nunca_lee_el_contenido_de_los_mensajes_ni_el_usuario(context):
    sql = _sin_comentarios(_metrica(context)["request"]).lower()
    columnas = set(re.findall(r"\b[a-z]\.([a-z_]+)\b", sql))
    assert not columnas & set(PROHIBIDAS), (context, columnas & set(PROHIBIDAS))


@pytest.mark.parametrize("context", CONTEXTS)
def test_sql_tradicional_de_edisa(context):
    sql = _metrica(context)["request"]
    assert not re.search(r"\bJOIN\b|\bON\b", sql, re.IGNORECASE), context
    assert not re.search(r"SELECT\s+\*", sql, re.IGNORECASE), context
    assert "FETCH FIRST" not in sql.upper(), context


def test_galileo_ventana_por_id_con_sondas():
    # GALILEO_LOG solo tiene índice por ID: nunca se filtra solo por FECHA
    sql = _metrica("galileo_llamadas")["request"]
    assert "(SELECT MIN(x.id) FROM galileo_log x WHERE x.id >= m.mx - k.salto)" in sql
    assert "(SELECT 250 * POWER(2, LEVEL - 1) salto FROM dual CONNECT BY LEVEL <= 8)" in sql
    assert "WHERE l.id > v.mx - v.salto" in sql
    assert "AND l.fecha > SYSDATE - 5 / 1440" in sql
    assert "DECODE(SIGN(r.n - 30), 1, '(otros)', r.dispositivo)" in sql


def test_galileo_clases_de_resultado():
    sql = _metrica("galileo_llamadas")["request"]
    for clase in ("'sin_respuesta'", "'2xx'", "'3xx'", "'4xx'", "'5xx'", "'otro'"):
        assert clase in sql, clase
    assert "WHEN l.status_code_respuesta IS NULL THEN 'sin_respuesta'" in sql


def test_lisa_peticiones_por_indice_de_fecha_y_patron_de_funcion():
    sql = _metrica("lisa_peticiones")["request"]
    assert "x.reception_date >= SYSDATE - 6 / 1440" in sql
    assert "x.reception_date < SYSDATE - 1 / 1440" in sql
    # el alias de la petición lleva los valores de la ruta: se publica el patrón
    assert "x.function_alias" not in sql
    assert "FROM lisa_function_mapping m WHERE m.id = s.clave" in sql
    assert "WHEN 0 THEN '(sin mapeo)'" in sql and "WHEN -1 THEN '(otras)'" in sql
    assert "a.n_peticiones <= 20 OR a.n_errores <= 20 OR a.n_segundos <= 20" in sql
    # dos mapeos con el mismo alias no pueden dar etiquetas repetidas
    assert sql.rstrip().endswith("GROUP BY funcion, error, tipo")


def test_lisa_tiempo_en_bd_nunca_supera_el_total():
    sql = _metrica("lisa_peticiones")["request"]
    assert "SUM(LEAST(t.segundos_bd, t.segundos)) segundos_bd" in sql
    assert "SUM(segundos) - SUM(segundos_bd) segundos_fuera_bd" in sql


def test_lisa_log_ventana_por_id_y_top_20():
    sql = _metrica("lisa_log")["request"]
    assert "(SELECT MIN(x.id) FROM lisa_log x WHERE x.id >= m.mx - k.salto)" in sql
    assert "WHERE l.id > v.mx - v.salto" in sql
    assert "AND l.log_date > SYSDATE - 5 / 1440" in sql
    assert "DECODE(SIGN(r.n - 20), 1, '(otras)', r.operacion)" in sql


def test_bloque_propio_delimitado_y_no_al_final():
    texto = open(TOML, encoding="utf-8").read()
    cabecera = texto.index("# Galileo y LISA: llamadas HTTP salientes de LIBRA")
    fin_jobs = texto.index('context = "jobs_fallidos_detalle"')
    cada_hora = texto.index("# Cada 1 h")
    assert fin_jobs < cabecera < cada_hora
    contexts = [m["context"] for m in _metricas()]
    i = contexts.index("galileo_llamadas")
    assert contexts[i:i + len(CONTEXTS)] == list(CONTEXTS)
    assert contexts[-1] not in CONTEXTS


# ── Grants y prueba de conexión ──────────────────────────────────────────────

def _bloque_grants():
    texto = open(SCRIPT, "rb").read().decode("cp1252")
    inicio = texto.index("-- Galileo y LISA (opcional)")
    return texto[inicio:texto.index("\r\n/\r\n", inicio)]


def test_script_concede_las_tablas_y_crea_sinonimos():
    bloque = _bloque_grants()
    for tabla in TABLAS:
        assert f"'{tabla}'" in bloque, tabla
    assert "GAL_PROXY_TRANSACTIONS" not in bloque  # no se usa para contar
    assert "'GRANT SELECT ON ' || v_tabla" in bloque
    assert "'CREATE OR REPLACE SYNONYM '" in bloque


def test_script_galileo_lisa_sigue_las_reglas_plsql_de_edisa():
    bloque = _bloque_grants()
    declare = bloque[bloque.index("DECLARE"):bloque.index("BEGIN")]
    assert ":=" not in declare                                          # 0038
    assert "FOR r_tabla IN (SELECT t.table_name" in bloque              # 0048
    assert bloque.count("EXECUTE IMMEDIATE v_sentencia;") == 2          # 0052
    assert "enquote_name(str => v_usuario, capitalize => FALSE)" in bloque  # 0039
    assert "dbms_assert.schema_name(v_esquema)" in bloque
    assert "IF v_esquema IS NOT NULL THEN" in bloque


def test_probar_conexion_comprueba_las_mismas_tablas():
    assert {t.upper() for t in TABLAS_GALILEO_LISA} == TABLAS


class _Cursor:
    def __init__(self, sin_permiso):
        self.sin_permiso = sin_permiso

    def execute(self, sql):
        tabla = re.search(r"FROM\s+(\S+)", sql).group(1)
        if tabla in self.sin_permiso:
            raise Exception("ORA-00942: la tabla o vista no existe")

    def fetchone(self):
        return ("X",)


class _Conexion:
    version = "19.0"
    call_timeout = 0

    def __init__(self, sin_permiso):
        self.sin_permiso = sin_permiso

    def cursor(self):
        return _Cursor(self.sin_permiso)

    def close(self):
        pass


def test_sin_tablas_de_galileo_y_lisa_solo_avisa():
    con = _Conexion(set(TABLAS_GALILEO_LISA))
    r = probar("h:1/s", "u", "p", conectar=lambda **kw: con)
    assert r["faltan"] == []
    assert len([a for a in r["avisos"] if "Galileo · Llamadas y LISA" in a]) == 4


def test_usuario_cdb_no_comprueba_las_tablas_de_libra():
    con = _Conexion(set(TABLAS_GALILEO_LISA))
    r = probar("h:1/s", "u", "p", conectar=lambda **kw: con, tipo="cdb")
    assert not [a for a in r["avisos"] if "Galileo" in a]


# ── Dashboard ────────────────────────────────────────────────────────────────

def _dash():
    with open(DASH, encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    for p in d.get("panels", []):
        yield p
        yield from _paneles(p)


def _exprs(d):
    return [t["expr"] for p in _paneles(d) for t in p.get("targets", [])]


def test_dashboard_en_la_carpeta_galileo():
    d = _dash()
    assert d["uid"] == "galileo-llamadas-lisa"
    assert d["title"] == "Galileo · Llamadas y LISA"
    assert "pulse" in d["tags"]


def test_dashboard_solo_usa_metricas_que_existen():
    existentes = _nombres_de_metricas()
    usadas = set()
    for e in _exprs(_dash()):
        usadas.update(re.findall(r"oracledb_\w+", e))
    assert usadas, "sin consultas"
    assert usadas <= existentes, usadas - existentes
    for m in ("oracledb_galileo_llamadas_llamadas", "oracledb_lisa_peticiones_segundos_bd",
              "oracledb_lisa_peticiones_segundos_fuera_bd", "oracledb_lisa_log_errores"):
        assert m in usadas, m


def test_dashboard_filtra_por_la_bd_y_variables_de_texto_con_regex():
    for e in _exprs(_dash()):
        for m in re.finditer(r"oracledb_\w+\{", e):
            selector = e[m.end():e.index('"}', m.end()) + 1] if '"}' in e[m.end():] else ""
            assert 'database=~"$database"' in selector, e
        assert 'dispositivo=~"$dispositivo"' not in e and 'funcion=~"$funcion"' not in e, e


def test_dashboard_totales_del_rango_con_la_ventana_de_5_min():
    # cada serie es lo de los últimos 5 min, leída cada 15 s: 20 muestras
    for e in _exprs(_dash()):
        if "[$__range]" in e and "/ 20" not in e and "increase(" not in e:
            assert re.search(r"\) / \(?sum", e) or e.startswith("100 *"), e


def test_dashboard_cifras_de_galileo_con_el_contador():
    # [1] y [2]: increase() del contador diario, no la suma de ventanas de 5 min
    exprs = {p["id"]: p["targets"][0]["expr"] for p in _paneles(_dash()) if p["id"] in (1, 2)}
    for e in exprs.values():
        assert e.startswith("round(sum(increase(oracledb_galileo_contador_llamadas_total{"), e
        assert e.endswith("[$__range])))"), e
        assert 'dispositivo=~"${dispositivo:regex}"' in e and "/ 20" not in e, e
    assert 'resultado=~"4xx|5xx|sin_respuesta"' in exprs[2]
    assert "resultado" not in exprs[1]
    assert "oracledb_galileo_contador_llamadas_total" in _nombres_de_metricas()


def test_dashboard_paneles_pedidos():
    titulos = [p.get("title", "") for p in _paneles(_dash())]
    for t in ("Llamadas y errores por dispositivo y programa (rango)",
              "Funciones LISA: más lentas y con más errores (rango)",
              "Tiempo en BD frente a fuera de BD",
              "Errores internos por operación y prioridad (rango)",
              "Logs y trazas"):
        assert t in titulos, t


def test_dashboard_enlaces_a_loki_y_tempo():
    from urllib.parse import unquote
    texto = [p for p in _paneles(_dash()) if p["type"] == "text"][0]["options"]["content"]
    texto = unquote(texto)
    assert '{service_name=\\"gal_lisa\\"}' in texto
    assert '{service_name=\\"gal_proxy\\"}' in texto
    assert '"uid":"tempo"' in texto and "resource.service.name=~" in texto


def test_dashboard_tablas_en_formato_tabla():
    for p in _paneles(_dash()):
        if p["type"] == "table":
            assert all(t.get("format") == "table" for t in p["targets"]), p["title"]


# ── Reglas de aviso ──────────────────────────────────────────────────────────

def _reglas():
    with open(ALERTAS, encoding="utf-8") as f:
        d = yaml.safe_load(f)
    assert len(d["groups"]) == 1 and d["groups"][0]["folder"] == "Galileo"
    return d["groups"][0]["rules"]


def test_las_cuatro_reglas_con_sus_etiquetas():
    reglas = {r["uid"]: r for r in _reglas()}
    assert set(reglas) == {"galileo-errores-dispositivo", "lisa-funcion-errores", "lisa-funcion-lenta",
                           "lisa-errores-internos"}
    assert reglas["galileo-errores-dispositivo"]["labels"]["origen"] == "galileo"
    for uid in ("lisa-funcion-errores", "lisa-funcion-lenta", "lisa-errores-internos"):
        assert reglas[uid]["labels"]["origen"] == "lisa"
    assert reglas["lisa-funcion-lenta"]["labels"]["tipo"] == "lentitud"
    for r in reglas.values():
        assert set(r["labels"]) == {"origen", "severidad", "tipo"}
        assert r["labels"]["severidad"] == "aviso"
        assert r["noDataState"] == "OK"


def test_reglas_solo_usan_metricas_que_existen():
    existentes = _nombres_de_metricas()
    for r in _reglas():
        expr = r["data"][0]["model"]["expr"]
        usadas = set(re.findall(r"oracledb_\w+", expr))
        assert usadas and usadas <= existentes, (r["uid"], usadas - existentes)


def test_reglas_de_lisa_prudentes_frente_a_notificacion_error():
    # LISA ya notifica cada petición con error: aquí solo ráfagas sostenidas
    for r in _reglas():
        umbral = r["data"][2]["model"]["conditions"][0]["evaluator"]["params"][0]
        if r["labels"]["tipo"] == "errores":
            assert umbral >= 9, r["uid"]
            assert r["for"] in ("10m", "15m"), r["uid"]
    texto = open(ALERTAS, encoding="utf-8").read()
    assert "notificacion_error" in texto


def test_uids_de_alertas_unicos_entre_ficheros():
    uids = []
    for f in os.listdir(os.path.join(PROV, "alerting")):
        with open(os.path.join(PROV, "alerting", f), encoding="utf-8") as fh:
            for g in yaml.safe_load(fh)["groups"]:
                uids += [r["uid"] for r in g["rules"]]
    assert len(uids) == len(set(uids))


# ── BD real (opcional) ───────────────────────────────────────────────────────

@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("context", CONTEXTS)
def test_colector_en_oracle(context):
    oracledb = pytest.importorskip("oracledb")
    m = _metrica(context)
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        con.call_timeout = 10000
        cur = con.cursor()
        cur.execute(m["request"])
        columnas = [c[0].lower() for c in cur.description]
        filas = cur.fetchall()
    assert columnas == m["labels"] + [c for c in columnas if c not in m["labels"]]
    assert set(columnas) == set(m["labels"]) | set(m["metricsdesc"])
    etiquetas = [tuple(f[:len(m["labels"])]) for f in filas]
    assert len(etiquetas) == len(set(etiquetas)), "etiquetas repetidas"
