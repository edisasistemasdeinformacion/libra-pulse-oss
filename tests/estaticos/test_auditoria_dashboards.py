# Tests estáticos de la auditoría de datos de los dashboards (16-12-2026): que
# una persona no técnica entienda cada panel. Reglas de la auditoría para los
# dashboards de esta parte: descripción en lenguaje claro, texto de «sin datos»
# que explique la causa, sin «-» ni valores crudos en leyendas y tablas.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import json
import os
import re

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
DASHBOARDS = {
    "inicio": "dashboards-inicio/pulse-inicio.json",
    "resumen": "dashboards-oracle/oracle-resumen.json",
    "incidencias": "dashboards-oracle/oracle-incidencias.json",
    "alertas": "dashboards-oracle/oracle-alertas-libra.json",
    "sql": "dashboards-oracle/oracle-sql.json",
    "statspack": "dashboards-oracle/oracle-statspack.json",
    "lisa": "dashboards/galileo-llamadas-lisa.json",
}
# Etiquetas que llegan con valores crudos y se pasan a texto con label_replace
CRUDAS = ["clase", "estadistica", "modo", "tipo", "resultado", "gal_proxy", "error", "dispositivo"]


def _dash(nombre):
    with open(os.path.join(PROV, DASHBOARDS[nombre]), encoding="utf-8") as f:
        return json.load(f)


def _paneles(d):
    def walk(ps):
        for p in ps:
            yield p
            yield from walk(p.get("panels", []))
    return [p for p in walk(d["panels"]) if p["type"] not in ("row", "text")]


def _panel(nombre, pid):
    return [p for p in _paneles(_dash(nombre)) if p["id"] == pid][0]


def _expr(p, ref="A"):
    return [t for t in p["targets"] if t["refId"] == ref][0]["expr"]


@pytest.mark.parametrize("nombre", sorted(DASHBOARDS))
def test_todo_panel_con_descripcion_y_sin_datos(nombre):
    for p in _paneles(_dash(nombre)):
        d = (p.get("description") or "").strip()
        assert len(d) > 40, (p["id"], p.get("title"), d)
        assert not d.startswith("Pulsa"), (p["id"], d)
        nv = p.get("fieldConfig", {}).get("defaults", {}).get("noValue")
        assert nv and nv not in ("-", "Sin datos"), (p["id"], p.get("title"), nv)


@pytest.mark.parametrize("nombre", sorted(DASHBOARDS))
def test_leyendas_sin_valores_crudos(nombre):
    for p in _paneles(_dash(nombre)):
        for t in p.get("targets", []):
            lf = t.get("legendFormat") or ""
            assert not re.search(r"\b[a-z_]+=\{\{", lf), (p["id"], lf)
            for etiqueta in CRUDAS:
                if "{{" + etiqueta + "}}" in lf:
                    assert f'label_replace(' in t["expr"] and f'"{etiqueta}"' in t["expr"], (p["id"], etiqueta)


# ── Inicio ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pid", [7, 8])
def test_inicio_lrs_y_portal_no_instalados(pid):
    p = _panel("inicio", pid)
    mapeos = json.dumps(p["fieldConfig"]["defaults"]["mappings"], ensure_ascii=False)
    assert '"-1": {"text": "No instalado"' in mapeos


# ── Oracle · Resumen ────────────────────────────────────────────────────────

def test_resumen_en_marcha_desde_es_una_fecha():
    p = _panel("resumen", 2)
    assert _expr(p).startswith("(time() - min(oracledb_instancia_uptime_segundos")
    assert _expr(p).endswith(") * 1000")
    assert p["fieldConfig"]["defaults"]["unit"] == "dateTimeAsLocal"


def test_resumen_invalidos_explica_el_filtro_de_esquema():
    assert "Esquema" in _panel("resumen", 6)["description"]


def test_resumen_pga_objetivo_y_limite_solo_si_estan_puestos():
    p = _panel("resumen", 15)
    for t in p["targets"]:
        if "pga_objetivo" in t["expr"] or "pga_limite" in t["expr"]:
            assert t["expr"].endswith(" > 0")


# ── Oracle · Incidencias ────────────────────────────────────────────────────

def test_incidencias_jobs_fallidos_nombre_del_job():
    org = _panel("incidencias", 5)["transformations"]
    rn = [x for x in org if x["id"] == "organize"][0]["options"]["renameByName"]
    # job choca con la etiqueta de Prometheus (exported_job); el colector la llamará nombre_job
    assert rn["exported_job"] == "Job" and rn["nombre_job"] == "Job"
    assert _panel("incidencias", 5)["fieldConfig"]["defaults"]["noValue"] == "Ningún job ha fallado en la última hora"


# ── Oracle · Alertas LIBRA ──────────────────────────────────────────────────

@pytest.mark.parametrize("pid", [11, 12])
def test_alertas_solo_las_que_han_corrido_en_24_h(pid):
    p = _panel("alertas", pid)
    assert "(time() - oracledb_alrt_ultima_fecha{" in _expr(p) and "< 86400)" in _expr(p)
    assert "24 h" in p["title"]


@pytest.mark.parametrize("pid", [13, 18])
def test_alertas_umbral_cero_es_sin_umbral(pid):
    texto = json.dumps(_panel("alertas", pid)["fieldConfig"], ensure_ascii=False)
    assert '"0": {"text": "Sin umbral"' in texto


def test_alertas_sin_job_sin_celdas_vacias():
    texto = json.dumps(_panel("alertas", 19)["fieldConfig"], ensure_ascii=False)
    assert texto.count('"match": "null", "result": {"text": "No"') == 2


# ── Oracle · SQL ────────────────────────────────────────────────────────────

def test_sql_top_10_del_rango_entero():
    e = _expr(_panel("sql", 3))
    assert "topk(10, sum by (database, sql_id) (sum_over_time(" in e and "[$__range] @ end())))" in e


def test_sql_texto_no_disponible():
    for pid in (2, 5):
        texto = json.dumps(_panel("sql", pid)["fieldConfig"], ensure_ascii=False)
        assert "Texto no disponible" in texto


# ── Oracle · Statspack ──────────────────────────────────────────────────────

def test_statspack_execute_to_parse_nunca_negativo():
    assert _expr(_panel("statspack", 11)).startswith("clamp_min(100 * (1 - ")


def test_statspack_ventana_del_rate_segun_el_dato():
    assert _panel("statspack", 16)["interval"] == "5m"  # dato cada minuto
    for pid in (31, 34):
        assert _panel("statspack", pid)["interval"] == "10m"  # dato cada 5 min
    assert "> 0" not in _expr(_panel("statspack", 34))


def test_statspack_segmentos_sin_guiones_ni_ceros():
    for pid in (26, 27, 28):
        texto = json.dumps(_panel("statspack", pid)["fieldConfig"], ensure_ascii=False)
        assert "Sin partición" in texto and "Objeto borrado" in texto
    for t in _panel("statspack", 28)["targets"]:
        assert t["expr"].endswith("[$__range])) > 0)")


# ── Galileo · Llamadas y LISA ───────────────────────────────────────────────

def test_lisa_sin_dispositivo_con_nombre():
    texto = json.dumps(_panel("lisa", 8)["fieldConfig"], ensure_ascii=False)
    assert "(sin dispositivo)" in texto and "(sin programa)" in texto
