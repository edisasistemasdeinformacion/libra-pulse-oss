# Tests del dashboard Oracle · Statspack y del panel «Texto completo».
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle/test_dashboard_statspack.py -q
import json
import os
import re
import tomllib

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DIR = os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-oracle")
STATSPACK = os.path.join(DIR, "oracle-statspack.json")
SQL = os.path.join(DIR, "oracle-sql.json")
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")

CONSULTA_TEXTO = '{job="oracle-sqltext", database=~"$database"} | sql_id="$sql_id"'


def _cargar(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    """Paneles de primer nivel y los anidados en filas plegadas."""
    for p in d["panels"]:
        yield p
        for q in p.get("panels", []):
            yield q


def _metricas_toml():
    with open(TOML, "rb") as f:
        catalogo = tomllib.load(f)
    return {f"oracledb_{m['context']}_{c}" for m in catalogo["metric"] for c in m["metricsdesc"]}


def test_uid_titulo_tag_y_variables():
    d = _cargar(STATSPACK)
    assert d["uid"] == "oracle-statspack"
    assert d["title"] == "Oracle · Statspack"
    assert "oracle" in d["tags"] and "pulse" in d["tags"]
    nombres = [v["name"] for v in d["templating"]["list"]]
    assert nombres == ["cdb", "instalacion", "database", "esquema", "sql_id"]
    sql = {v["name"]: v for v in _cargar(SQL)["templating"]["list"]}
    for v in d["templating"]["list"]:
        assert v["query"] == sql[v["name"]]["query"], v["name"]


def test_cabecera_navegacion_e_informe():
    d = _cargar(STATSPACK)
    assert [e["title"] for e in d["links"]] == ["Inicio", "Pulse", "Ayuda", "Informe Statspack"]
    informe = d["links"][3]
    assert informe["type"] == "link"
    assert informe["url"] == "/statspack/informe?${database:queryparam}&from=${__from}&to=${__to}"
    assert informe["targetBlank"] is True


def test_filas_en_el_orden_del_informe():
    d = _cargar(STATSPACK)
    filas = [p["title"] for p in d["panels"] if p["type"] == "row"]
    assert filas == ["Carga por segundo", "Eficiencia", "Top eventos de espera", "Top SQL",
                     "Segmentos", "E/S por tablespace y fichero", "Latches", "Undo"]


def test_cada_panel_dice_su_seccion_y_vista():
    d = _cargar(STATSPACK)
    for p in _paneles(d):
        if p["type"] in ("row", "text"):
            continue
        desc = p.get("description", "")
        assert "Statspack:" in desc, p["title"]
        assert re.search(r"V\$[A-Z_]+", desc), p["title"]


def test_consultas_usan_metricas_que_existen():
    existentes = _metricas_toml()
    d = _cargar(STATSPACK)
    usadas = set()
    for p in _paneles(d):
        if p.get("datasource", {}).get("type") != "prometheus":
            continue
        for t in p.get("targets", []):
            usadas |= set(re.findall(r"oracledb_[a-z_]+", t["expr"]))
    assert usadas
    assert usadas - existentes == set()


def _texto_completo(d):
    paneles = [p for p in _paneles(d) if p["type"] == "logs" and p["title"].startswith("Texto completo")]
    assert len(paneles) == 1
    return paneles[0]


def test_texto_completo_en_los_dos_dashboards():
    for ruta in (STATSPACK, SQL):
        p = _texto_completo(_cargar(ruta))
        assert p["datasource"]["type"] == "loki"
        assert p["targets"][0]["expr"] == CONSULTA_TEXTO
        assert p["timeFrom"] == "30d"
        assert p["options"]["sortOrder"] == "Descending"
        assert "SQL_ID" in p["fieldConfig"]["defaults"]["noValue"]


def test_top_sql_clic_elige_el_sql_id():
    d = _cargar(STATSPACK)
    fila = [p["title"] for p in d["panels"]]
    inicio = fila.index("Top SQL")
    fin = fila.index("Segmentos")
    tablas = [p for p in d["panels"][inicio + 1:fin] if p["type"] == "table"]
    assert len(tablas) == 5
    for p in tablas:
        texto = json.dumps(p["fieldConfig"]["overrides"], ensure_ascii=False)
        assert ("/d/oracle-statspack/?${__url_time_range}&${cdb:queryparam}&${instalacion:queryparam}"
                "&${database:queryparam}&${esquema:queryparam}&var-sql_id=${__value.raw}") in texto, p["title"]


WIKI = os.path.join(RAIZ, "wiki")


def _wiki(nombre):
    with open(os.path.join(WIKI, nombre), encoding="utf-8") as f:
        return f.read()


def test_wiki_del_dashboard():
    pagina = _wiki("08-dashboard-statspack.md")
    for seccion in ("Carga por segundo", "Eficiencia", "Top eventos de espera", "Top SQL",
                    "Segmentos", "E/S por tablespace y fichero", "Latches", "Undo"):
        assert seccion in pagina, seccion
    for grant in ("GRANT SELECT ON sys.v_$system_event", "GRANT SELECT ON sys.v_$librarycache",
                  "GRANT SELECT ON perfstat.stats$sqltext", "GRANT SELECT ON perfstat.stats$sql_summary",
                  "GRANT SELECT ON sys.v_$latch TO c##pulse_mon CONTAINER=CURRENT"):
        assert grant in pagina, grant
    assert "tal cual" in pagina and "[sentencia de seguridad omitida]" in pagina
    assert "todos sus literales" in pagina and "filtro por patrones" in pagina
    assert "ayuda:dashboard-statspack" in _wiki("01-inicio.md")
    assert "ayuda:dashboard-statspack" in _wiki("05-oracle.md")
    assert re.search(r"¿Qué pasó .*el día .* a las", _wiki("06-consultas-ia.md"))
