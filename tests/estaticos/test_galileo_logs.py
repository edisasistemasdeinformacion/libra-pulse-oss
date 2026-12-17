# Tests estáticos del cribado de logs de Galileo en Loki: patrones, paneles,
# alertas y pipelines de fichero de Alloy.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import json
import os
import re

import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIGS = os.path.join(RAIZ, "configs")
DASHBOARD = os.path.join(CONFIGS, "grafana", "provisioning", "dashboards", "galileo-metrics.json")
ALERTAS = os.path.join(CONFIGS, "grafana", "provisioning", "alerting", "galileo-alertas.yaml")

NIVELES_BAJOS = {"DEBUG", "TRACE", "INFO"}


def _yaml(ruta):
    with open(ruta, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _dashboard():
    with open(DASHBOARD, encoding="utf-8") as f:
        return json.load(f)


def _paneles_loki(d):
    for p in d["panels"]:
        if p.get("datasource", {}).get("uid") == "loki":
            yield p


def test_pattern_ingester_activo_y_agrupa_por_body():
    cfg = _yaml(os.path.join(CONFIGS, "loki", "loki-config.yaml"))
    assert cfg["pattern_ingester"]["enabled"] is True
    # Los logs OTLP de Galileo llevan el mensaje en "body"
    assert "body" in cfg["limits_config"]["pattern_ingester_tokenizable_json_fields_append"].split(",")


def test_paneles_de_logs_no_sacan_debug_por_defecto():
    d = _dashboard()
    variables = {v["name"]: v for v in d["templating"]["list"]}
    nivel = variables["nivel"]
    assert set(nivel["current"]["value"]).isdisjoint(NIVELES_BAJOS)
    assert {"ERROR", "WARN"} <= set(nivel["current"]["value"])
    for p in _paneles_loki(d):
        for t in p["targets"]:
            selector = re.search(r"\{[^}]*\}", t["expr"]).group(0)
            filtro = re.search(r'level=~"([^"]+)"', selector)
            assert filtro, f"{p['title']}: consulta Loki sin filtro de nivel: {t['expr']}"
            if filtro.group(1) != "$nivel":
                assert set(filtro.group(1).split("|")).isdisjoint(NIVELES_BAJOS), p["title"]


def test_filas_de_errores_de_galileo():
    titulos = {p["title"]: p for p in _dashboard()["panels"]}
    assert "Errores y avisos por servicio" in titulos
    assert "Top patrones de error y aviso" in titulos
    ultimos = titulos["Últimos errores (con enlace a la traza)"]
    enlaces = [
        link["url"]
        for o in ultimos["fieldConfig"]["overrides"]
        for prop in o["properties"] if prop["id"] == "links"
        for link in prop["value"]
    ]
    assert enlaces and all("tempo" in u and "${__value.raw}" in u for u in enlaces)


def test_paneles_sin_solapes_y_ids_unicos():
    paneles = _dashboard()["panels"]
    ids = [p["id"] for p in paneles]
    assert len(ids) == len(set(ids))
    ocupado = set()
    for p in paneles:
        g = p["gridPos"]
        celdas = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not celdas & ocupado, f"{p['title']} se solapa con otro panel"
        ocupado |= celdas


def test_alertas_de_galileo():
    reglas = [r for g in _yaml(ALERTAS)["groups"] for r in g["rules"]]
    assert reglas
    for r in reglas:
        assert r["labels"]["origen"] == "galileo"
        assert r["labels"]["severidad"] in ("aviso", "critico")
        assert r["labels"]["tipo"]
        assert r["noDataState"] == "OK"
        consulta = next(q for q in r["data"] if q["refId"] == "A")
        assert consulta["datasourceUid"] == "loki"
        assert 'service_name=~"gal_.*"' in consulta["model"]["expr"]
        assert 'level=~"ERROR|FATAL"' in consulta["model"]["expr"]
        assert "by (service_name)" in consulta["model"]["expr"]


def test_pipelines_de_fichero_de_galileo_siguen_en_alloy():
    # Hacen falta para servicios sin agente Java (ver PR del cribado de logs)
    with open(os.path.join(CONFIGS, "alloy", "config.alloy"), encoding="utf-8") as f:
        alloy = f.read()
    assert 'job      = "galileo-app"' in alloy
    assert 'job      = "galileo-request"' in alloy
