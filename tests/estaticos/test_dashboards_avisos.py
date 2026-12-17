# Tests estáticos de los arreglos de la revisión de dashboards y avisos:
# estado de error de las reglas, etiquetas y filtro de producción de los avisos
# de Oracle, y consultas de varios paneles.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import glob
import json
import os
import re

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
ALERTING = os.path.join(PROV, "alerting")
PROD = 'libra_codigo_instalacion!~"t.*|.*:9.*|"'


def _yaml(ruta):
    with open(ruta, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _json(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def _reglas(fichero=None):
    rutas = [os.path.join(ALERTING, fichero)] if fichero else sorted(glob.glob(os.path.join(ALERTING, "*.yaml")))
    for ruta in rutas:
        for g in _yaml(ruta)["groups"]:
            for r in g["rules"]:
                yield os.path.basename(ruta), r


def _expr(r):
    return [d for d in r["data"] if d["refId"] == "A"][0]["model"]["expr"]


def _panel(ruta, pid):
    def walk(ps):
        for p in ps:
            yield p
            yield from walk(p.get("panels", []))
    r = [p for p in walk(_json(os.path.join(PROV, ruta))["panels"]) if p.get("id") == pid]
    assert len(r) == 1, (ruta, pid)
    return r[0]


def _exprs(p):
    return {t["refId"]: t["expr"] for t in p["targets"]}


# ── Estado de error de las reglas ───────────────────────────────────────────

@pytest.mark.parametrize("fichero,r", list(_reglas()), ids=lambda x: x["uid"] if isinstance(x, dict) else x)
def test_reglas_mantienen_el_estado_si_falla_la_evaluacion(fichero, r):
    """Al arrancar Grafana, mientras el plugin del origen de datos no está
    registrado, la evaluación falla con plugin.notRegistered: no debe pasar a
    Error ni lanzar DatasourceError."""
    assert r["execErrState"] == "KeepLast"


def test_alertlog_critico_espera_2_minutos():
    r = dict((x["uid"], x) for _, x in _reglas("oracle-alertas.yaml"))["oracle-alertlog-critico"]
    assert r["for"] == "2m"


# ── Avisos de Oracle: etiquetas y producción ────────────────────────────────

SOLO_PRODUCCION = {"oracle-tablespace-lleno", "oracle-bloqueo-largo", "oracle-sesiones-limite"}
TODAS = {"oracle-bd-caida", "oracle-exporter-caido", "oracle-procesos-limite",
         "oracle-alertlog-critico", "oracle-exporter-lento"}


def _oracle():
    return dict((r["uid"], r) for _, r in _reglas("oracle-alertas.yaml"))


def test_reglas_oracle_clasificadas():
    assert set(_oracle()) == SOLO_PRODUCCION | TODAS


@pytest.mark.parametrize("uid", sorted(SOLO_PRODUCCION | TODAS))
def test_reglas_oracle_produccion_y_etiquetas(uid):
    r = _oracle()[uid]
    e = _expr(r)
    if uid in SOLO_PRODUCCION:
        assert e.count(PROD) == e.count("oracledb_"), e
    else:
        assert PROD not in e
    # Cada regla explica por qué vale para todas o solo para producción
    assert r["annotations"]["description"]
    if uid not in ("oracle-exporter-caido", "oracle-procesos-limite"):
        assert re.match(r"(max|min|sum) by \(cdb, libra_codigo_instalacion, database\b", e), e


def test_exporter_lento_toma_las_etiquetas_de_oracledb_up():
    e = _expr(_oracle()["oracle-exporter-lento"])
    assert "* on (database) group_left (cdb, libra_codigo_instalacion)" in e


def test_tipo_es_solo_la_categoria_de_enrutado():
    """En libra-alertas el tipo de alerta de LIBRA es tipo_alerta; tipo queda
    para la categoría de galileo, lisa y sondas."""
    for fichero, r in _reglas():
        if fichero == "libra-alertas.yaml":
            assert "tipo" not in r["labels"] and "tipo_alerta" in r["labels"] or \
                "tipo_alerta)" in _expr(r).split(" (label_replace(")[0], r["uid"]
        elif "tipo" in r["labels"]:
            assert fichero in ("galileo-alertas.yaml", "galileo-lisa-alertas.yaml", "sondas-alertas.yaml")


# ── Paneles ─────────────────────────────────────────────────────────────────

def test_duracion_de_lectura_solo_por_database():
    e = _exprs(_panel("dashboards-oracle/oracle-resumen.json", 13))["A"]
    assert "oracledb_exporter_last_database_scrape_duration_seconds{database=~\"$database\"}" in e


def test_espera_por_clase_en_sesiones_medias_y_no_en_segundos():
    p = _panel("dashboards-oracle/oracle-resumen.json", 12)
    assert "rate(oracledb_esperas_tiempo_cs" in _exprs(p)["A"]
    assert p["fieldConfig"]["defaults"]["unit"] != "s"


@pytest.mark.parametrize("pid", [38, 39])
def test_undo_errores_titulo_dice_que_es_el_maximo(pid):
    p = _panel("dashboards-oracle/oracle-statspack.json", pid)
    assert "max_over_time(" in _exprs(p)["A"]
    assert "máx. en 10 min" in p["title"]


def test_alertas_libra_tabla_y_stat_con_el_mismo_filtro_de_produccion():
    stat = _exprs(_panel("dashboards-oracle/oracle-alertas-libra.json", 9))["A"]
    tabla = _exprs(_panel("dashboards-oracle/oracle-alertas-libra.json", 19))["B"]
    assert "oracledb_alrt_sin_job_activa_produccion{" in stat and PROD in stat
    assert "oracledb_alrt_sin_job_activa_produccion{" in tabla and PROD in tabla


@pytest.mark.parametrize("pid", [1, 2, 3])
def test_alert_log_sale_tambien_el_del_cdb(pid):
    """Con una conexión tipo cdb, el alert.log lleva database=<conexión cdb> y
    libra_codigo_instalacion vacío: debe salir al elegir cualquier PDB."""
    e = _exprs(_panel("dashboards-oracle/oracle-incidencias.json", pid))["A"]
    assert '{job="oracle-alert", cdb=~"$cdb"' in e
    assert '| (libra_codigo_instalacion=~"$instalacion" and database=~"$database") or libra_codigo_instalacion=""' in e
    assert 'database=~"$database"}' not in e and 'database=~"$database",' not in e


def test_errores_por_codigo_aplica_los_renombrados():
    t = [x["id"] for x in _panel("dashboards-oracle/oracle-incidencias.json", 2)["transformations"]]
    assert t[:3] == ["labelsToFields", "merge", "organize"]


def test_coste_por_ejecucion_separa_por_database():
    for ref, e in _exprs(_panel("dashboards-oracle/oracle-sql.json", 5)).items():
        assert "max by (sql_id" not in e, ref
        assert e.count("max by (database, sql_id, texto, esquema, modulo)") >= 1, ref


@pytest.mark.parametrize("pid,ref", [(8, "E"), (11, "A")])
def test_tiempo_medio_galileo_sin_las_sin_respuesta_en_el_denominador(pid, ref):
    e = _exprs(_panel("dashboards/galileo-llamadas-lisa.json", pid))[ref]
    num, den = e.split(" / ", 1)
    assert "oracledb_galileo_llamadas_segundos" in num
    assert re.search(r'resultado!="sin_respuesta"\}(\[\$__range\]\))?\) > 0\)', den), den


def test_galileo_caidos_en_24_h():
    p = _panel("dashboards-inicio/pulse-inicio.json", 3)
    e = _exprs(p)["A"]
    assert "[24h]" in e and "[30d]" not in e
    assert "24 h" in p["description"]
