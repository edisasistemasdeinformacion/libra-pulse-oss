# Tests estáticos de los dashboards de Galileo, LRS y Portal: que una persona no
# técnica entienda cada panel y que nada salga vacío, con «N/A» o con valores
# crudos sin explicación.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import json
import os
import re

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
DASHBOARDS = {
    "galileo-metrics": os.path.join(PROV, "dashboards", "galileo-metrics.json"),
    "galileo-overview": os.path.join(PROV, "dashboards", "galileo-overview.json"),
    "lrs": os.path.join(PROV, "dashboards-lrs", "lrs-reporter.json"),
    "portal": os.path.join(PROV, "dashboards-portal", "b2x-metrics.json"),
}
TEXTOS_CRUDOS = {"N/A", "UP", "DOWN", "-", ".", "CAÍDO"}


def _cargar(nombre):
    with open(DASHBOARDS[nombre], encoding="utf-8") as f:
        return json.load(f)


def _paneles(nombre):
    """(id, tipo, título, descripción, defaults, consultas) de cada panel que no es fila."""
    d = _cargar(nombre)
    if "spec" in d:  # esquema v2 (LRS)
        for p in d["spec"]["elements"].values():
            s = p["spec"]
            viz = s["vizConfig"]
            consultas = [q["spec"]["query"]["spec"].get("expr") or q["spec"]["query"]["spec"].get("query", "")
                         for q in s["data"]["spec"]["queries"]]
            yield s["id"], viz["group"], s["title"], s.get("description"), viz["spec"]["fieldConfig"]["defaults"], consultas
        return

    def walk(ps):
        for p in ps:
            yield p
            yield from walk(p.get("panels", []))

    for p in walk(d["panels"]):
        if p["type"] == "row":
            continue
        yield (p["id"], p["type"], p.get("title", ""), p.get("description"),
               p.get("fieldConfig", {}).get("defaults", {}), [t.get("expr", "") for t in p.get("targets", [])])


@pytest.mark.parametrize("nombre", sorted(DASHBOARDS))
def test_todo_panel_tiene_descripcion_y_texto_sin_datos(nombre):
    for pid, tipo, titulo, desc, defaults, consultas in _paneles(nombre):
        if tipo == "text":
            continue
        assert desc and desc.strip(), f"{nombre} [{pid}] {titulo}: sin descripción"
        if any("vector(0)" in c and c.startswith("count(") for c in consultas):
            continue  # indicador de conexión: nunca sale vacío
        assert defaults.get("noValue"), f"{nombre} [{pid}] {titulo}: sin texto de «sin datos»"


@pytest.mark.parametrize("nombre", sorted(DASHBOARDS))
def test_sin_textos_crudos_en_los_valores(nombre):
    for pid, _, titulo, _, defaults, _ in _paneles(nombre):
        for m in defaults.get("mappings", []):
            opciones = m["options"]
            resultados = [opciones["result"]] if "result" in opciones else list(opciones.values())
            for r in resultados:
                assert r.get("text") not in TEXTOS_CRUDOS, f"{nombre} [{pid}] {titulo}: «{r.get('text')}»"
        assert defaults.get("noValue") not in TEXTOS_CRUDOS | {"0", "0%", "0 %"}, f"{nombre} [{pid}] {titulo}"


@pytest.mark.parametrize("nombre, aviso", [("lrs", "LRS no envía datos a este Pulse"),
                                           ("portal", "El Portal no envía datos a este Pulse")])
def test_lrs_y_portal_dicen_que_no_envian_datos(nombre, aviso):
    paneles = list(_paneles(nombre))
    assert any(tipo == "text" for _, tipo, *_ in paneles), "falta el panel de texto que explica el dashboard"
    indicador = [p for p in paneles if p[1] == "stat" and any("vector(0)" in c and c.startswith("count(") for c in p[5])]
    assert indicador, "falta el indicador de si envía datos"
    textos = [r["text"] for m in indicador[0][4]["mappings"]
              for r in ([m["options"]["result"]] if "result" in m["options"] else m["options"].values())]
    assert aviso in textos
    # Ningún panel muestra un 0 que parezca sano cuando no hay datos
    for pid, tipo, titulo, _, defaults, _ in paneles:
        for m in defaults.get("mappings", []):
            assert m["options"].get("match") != "null" or m["options"]["result"].get("text") not in {"0", "0%"}, titulo


def test_titulos_de_lrs_y_portal_en_castellano():
    ingles = re.compile(r"\b(Request|Rate|Error Boundary|Endpoint|Status Code|Uptime|Render|Frontend|Backend)\b")
    for nombre in ("lrs", "portal"):
        for pid, _, titulo, *_ in _paneles(nombre):
            assert not ingles.search(titulo), f"{nombre} [{pid}] «{titulo}»"


def test_lrs_misma_variable_para_metricas_y_logs():
    d = _cargar("lrs")
    nombres = [v["spec"]["name"] for v in d["spec"]["variables"]]
    assert "servicio_log" not in nombres
    for pid, _, titulo, _, _, consultas in _paneles("lrs"):
        for c in consultas:
            if "$service" in c:
                assert '(.+/)?$service' in c, f"[{pid}] {titulo}: {c}"


def test_galileo_oom_busca_solo_en_el_mensaje():
    for pid, _, titulo, _, _, consultas in _paneles("galileo-metrics"):
        if "OOM" in titulo:
            assert all("line_format `{{.body}}`" in c for c in consultas), consultas
            return
    pytest.fail("no está el panel de memoria agotada (OOM)")


def test_galileo_series_temporales_sin_ventana_fija():
    for nombre in ("galileo-metrics", "portal"):
        for pid, tipo, titulo, _, _, consultas in _paneles(nombre):
            if tipo == "timeseries":
                for c in consultas:
                    assert "[5m]" not in c, f"{nombre} [{pid}] {titulo}: usa $__rate_interval"


def test_servidor_de_pulse_sin_series_repetidas_por_reinicio():
    for pid, _, titulo, _, _, consultas in _paneles("galileo-overview"):
        for c in consultas:
            for m in re.finditer(r'node_\w+\{job="integrations/unix"[^}]*\}', c):
                antes = c[:m.start()]
                assert "max without(instance) (" in antes[-30:] or "sum" in antes or "avg" in antes, f"[{pid}] {titulo}: {c}"


def test_tempo_span_metrics_con_db_system():
    with open(os.path.join(RAIZ, "configs", "tempo", "tempo-config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    assert "db.system" in cfg["metrics_generator"]["processor"]["span_metrics"]["dimensions"]
