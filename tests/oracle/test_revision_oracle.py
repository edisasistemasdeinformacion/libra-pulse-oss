# Hallazgos de la review de la parte Oracle (cardinalidad de sesion_bd, bloqueo
# en RAC, totales sacados del detalle y alrt_motor partido en dos).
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
ORACLE = os.path.join(PROV, "dashboards-oracle")
SESIONES = os.path.join(ORACLE, "oracle-sesiones.json")
CARGA = os.path.join(ORACLE, "oracle-carga.json")

# Etiquetas que cambian a cada llamada: fuera de sesion_bd
CAMBIANTES = ("evento", "sql_id")
# Las que pone el exporter o Alloy a toda métrica
COMUNES = {"cdb", "database", "instance", "job", "libra_codigo_instalacion"}


def _metricas():
    with open(TOML, "rb") as f:
        return tomllib.load(f)["metric"]


def _metrica(context):
    encontradas = [m for m in _metricas() if m["context"] == context]
    assert len(encontradas) == 1, context
    return encontradas[0]


def _json(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    def recorrer(ps):
        for p in ps:
            yield p
            yield from recorrer(p.get("panels", []))
    return list(recorrer(d["panels"]))


def _exprs_de_todo():
    """(sitio, expr) de todos los dashboards y reglas de alerta."""
    for raiz, _, ficheros in os.walk(PROV):
        for f in ficheros:
            ruta = os.path.join(raiz, f)
            if f.endswith(".json"):
                for p in _paneles(_json(ruta)) if "panels" in _json(ruta) else []:
                    for t in p.get("targets", []):
                        yield (f, p.get("title")), t.get("expr", "")
                for v in _json(ruta).get("templating", {}).get("list", []) if f.endswith(".json") else []:
                    q = v.get("query")
                    yield (f, v.get("name")), q.get("query", "") if isinstance(q, dict) else str(q or "")
            elif f.endswith((".yaml", ".yml")):
                with open(ruta, encoding="utf-8") as fh:
                    yield (f, "fichero"), fh.read()


# ── 1. sesion_bd: solo etiquetas de identidad ────────────────────────────────

def test_sesion_bd_sin_etiquetas_que_cambian_a_cada_llamada():
    m = _metrica("sesion_bd")
    for label in CAMBIANTES:
        assert label not in m["labels"], label
    sql = m["request"]
    assert "s.sql_id" not in sql and "s.event" not in sql
    # Identidad para cruzar frmweb -> SID -> proceso de BD (PR #76)
    for label in ("sid", "serial", "spid", "proceso_cliente", "puerto_cliente", "maquina"):
        assert label in m["labels"], label


def test_sesion_bd_con_modulo():
    # Identifica las sesiones de IA (módulo claude-...) y de otras herramientas,
    # como el informe Statspack
    m = _metrica("sesion_bd")
    assert "modulo" in m["labels"]
    assert "NVL(SUBSTR(s.module, 1, 48), '-') modulo" in m["request"]
    for ruta, titulo in ((SESIONES, "Sesiones en base de datos (ahora)"), (CARGA, "Sesiones en la BD")):
        (p,) = [p for p in _paneles(_json(ruta)) if p.get("title") == titulo]
        (org,) = [x["options"] for x in p["transformations"] if x["id"] == "organize"]
        assert org["renameByName"]["modulo"] == "Módulo" and "modulo" in org["indexByName"], titulo


def test_sesion_bd_sin_sesiones_sin_usuario():
    # Conexiones a medio abrir: el 40 % de las series en LATEST
    assert "AND s.username IS NOT NULL" in _metrica("sesion_bd")["request"]


def test_lo_que_se_quita_de_sesion_bd_sigue_en_sesiones_detalle():
    labels = _metrica("sesiones_detalle")["labels"]
    assert "modulo" in labels
    for label in CAMBIANTES:
        assert label in labels, label


@pytest.mark.parametrize("ruta,titulo", [
    (SESIONES, "Sesiones en base de datos (ahora)"),
    (CARGA, "Sesiones en la BD"),
], ids=["sesiones", "carga"])
def test_paneles_de_sesion_bd_solo_usan_sus_etiquetas(ruta, titulo):
    labels = set(_metrica("sesion_bd")["labels"]) | COMUNES
    (p,) = [p for p in _paneles(_json(ruta)) if p.get("title") == titulo]
    for t in p["targets"]:
        assert "oracledb_sesion_bd_" in t["expr"]
        for sel in re.findall(r"oracledb_sesion_bd_\w+\{([^}]*)\}", t["expr"]):
            for label in re.findall(r"(\w+)\s*=~", sel):
                assert label in labels, (titulo, label)
    (org,) = [x["options"] for x in p["transformations"] if x["id"] == "organize"]
    columnas = set(org["renameByName"]) | set(org["indexByName"])
    assert not columnas & set(CAMBIANTES), titulo
    assert columnas - {"Value #A", "Value #B"} <= labels, columnas - labels
    assert sorted(org["indexByName"].values()) == list(range(len(org["indexByName"])))
    assert all(o["matcher"].get("options") != "SQL_ID" for o in p["fieldConfig"]["overrides"])


def test_variables_maquina_y_pid_de_sesiones_siguen_en_sesion_bd():
    d = _json(SESIONES)
    nombres = {v["name"] for v in d["templating"]["list"]}
    assert {"maquina", "pid"} <= nombres
    labels = set(_metrica("sesion_bd")["labels"])
    assert {"maquina", "proceso_cliente"} <= labels


def test_nadie_filtra_sesion_bd_por_las_etiquetas_quitadas():
    for sitio, expr in _exprs_de_todo():
        for sel in re.findall(r"oracledb_sesion_bd_\w+\{([^}]*)\}", expr):
            for label in CAMBIANTES:
                assert not re.search(r"\b" + label + r"\s*[=!]", sel), (sitio, expr)
        assert not re.search(r"by\s*\([^)]*\b(modulo|evento|sql_id)\b[^)]*\)\s*\(?\s*oracledb_sesion_bd_", expr), sitio


# ── 5 y 6. bloqueo: objeto sin «.» y bloqueador de otra instancia ───────────

def test_bloqueo_objeto_con_nvl2():
    sql = _metrica("bloqueo")["request"]
    assert "NVL2(o.object_name, o.owner || '.' || o.object_name, '-') objeto" in sql
    assert "NVL(o.owner || '.' || o.object_name, '-')" not in sql


def test_bloqueo_cruza_el_bloqueador_solo_si_es_de_esta_instancia():
    sql = _metrica("bloqueo")["request"]
    inst = "NVL2(s.final_blocking_session, s.final_blocking_instance, s.blocking_instance)"
    actual = "TO_NUMBER(SYS_CONTEXT('USERENV', 'INSTANCE'))"
    assert ("b.sid(+) = CASE WHEN " + inst + " = " + actual
            + " THEN NVL(s.final_blocking_session, s.blocking_session) END") in sql
    assert "b.sid(+) = NVL(s.final_blocking_session, s.blocking_session)" not in sql
    assert ("CASE WHEN " + inst + " <> " + actual + " THEN 'otra instancia ' || TO_CHAR("
            + inst + ") ELSE NVL(b.status, '-') END bloqueador_estado") in sql


# ── 7. Totales de inválidos y jobs fallidos, con sum() del detalle ──────────

def test_sin_colectores_de_total_duplicados():
    contexts = {m["context"] for m in _metricas()}
    assert "invalidos" not in contexts and "jobs_fallidos" not in contexts
    assert {"invalidos_detalle", "jobs_fallidos_detalle"} <= contexts


def test_nadie_usa_los_totales_quitados():
    for sitio, expr in _exprs_de_todo():
        assert "oracledb_invalidos_total" not in expr, sitio
        assert "oracledb_jobs_fallidos_total" not in expr, sitio


# ── 8. alrt_motor: ALRT_JOB y DBA_SCHEDULER_JOBS por separado ───────────────

def test_alrt_motor_en_dos_consultas_independientes():
    partes = [m for m in _metricas() if m["context"] == "alrt_motor"]
    assert len(partes) == 2
    for m in partes:
        tablas = re.findall(r"FROM\s+(\w+)", m["request"])
        tablas = {t.lower() for t in tablas} - {"user_synonyms"}
        assert len(tablas) == 1, tablas
    columnas = [c for m in partes for c in m["metricsdesc"]]
    assert sorted(columnas) == ["arrancado", "job_control", "jobs_motor", "parada_pedida"]


def test_metricas_de_alrt_motor_usadas_siguen_existiendo():
    columnas = {c for m in _metricas() if m["context"] == "alrt_motor" for c in m["metricsdesc"]}
    usadas = set()
    for _, expr in _exprs_de_todo():
        usadas |= set(re.findall(r"oracledb_alrt_motor_(\w+)", expr))
    assert usadas and usadas <= columnas, usadas - columnas


def test_reglas_de_alerta_cargan():
    for raiz, _, ficheros in os.walk(os.path.join(PROV, "alerting")):
        for f in ficheros:
            if f.endswith((".yaml", ".yml")):
                with open(os.path.join(raiz, f), encoding="utf-8") as fh:
                    assert yaml.safe_load(fh) is not None, f
