# Tests estáticos de los dashboards Oracle · Sesiones y bloqueos, Oracle ·
# Almacenamiento y Forms y Reports: que una persona no técnica entienda cada
# panel y que nada salga vacío, con guiones o con valores crudos de Oracle.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import json
import os

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
SESIONES = os.path.join("dashboards-oracle", "oracle-sesiones.json")
ALMACENAMIENTO = os.path.join("dashboards-oracle", "oracle-almacenamiento.json")
FORMS = os.path.join("dashboards-weblogic", "weblogic-forms-reports.json")


def _json(ruta):
    with open(os.path.join(PROV, ruta), encoding="utf-8") as f:
        return json.load(f)


def _paneles(ruta):
    return {p["id"]: p for p in _json(ruta)["panels"]}


def _expr(p, ref="A"):
    return [t for t in p["targets"] if t["refId"] == ref][0]["expr"]


def _mapeos(p, columna):
    for o in p["fieldConfig"]["overrides"]:
        if o["matcher"] == {"id": "byName", "options": columna}:
            for x in o["properties"]:
                if x["id"] == "mappings":
                    return {k: v["text"] for m in x["value"] if m["type"] == "value"
                            for k, v in m["options"].items()}
    return {}


def _nombres(p):
    return {o["matcher"]["options"]: x["value"] for o in p["fieldConfig"]["overrides"]
            for x in o["properties"] if x["id"] == "displayName"}


@pytest.mark.parametrize("ruta", [SESIONES, ALMACENAMIENTO, FORMS])
def test_todo_panel_con_descripcion_y_texto_sin_datos(ruta):
    for p in _json(ruta)["panels"]:
        if p["type"] in ("row", "text"):
            continue
        assert p.get("description", "").strip(), (ruta, p["id"], p["title"])
        assert p["fieldConfig"]["defaults"].get("noValue", "").strip(), (ruta, p["id"], p["title"])


@pytest.mark.parametrize("ruta", [SESIONES, ALMACENAMIENTO])
def test_tablas_oracle_sin_guiones(ruta):
    """Las tablas traducen el «-» y el «.» de los colectores."""
    for p in _json(ruta)["panels"]:
        if p["type"] != "table":
            continue
        m = p["fieldConfig"]["defaults"]["mappings"]
        valores = {k for x in m if x["type"] == "value" for k in x["options"]}
        assert {"-", "."} <= valores, p["title"]
        assert any(x["type"] == "special" and x["options"]["match"] == "empty" for x in m), p["title"]


def test_sesiones_bloqueos_legibles():
    p = _paneles(SESIONES)
    assert '"bloqueador_usuario_libra", "Fuera de LIBRA", "bloqueador_usuario_libra", "-"' in _expr(p[4])
    assert '"programa", "Fuera de LIBRA", "programa", "-"' in _expr(p[10])
    for pid in (5, 7):
        assert _mapeos(p[pid], "Objeto bloqueado")["."] != "."
        assert _mapeos(p[pid], "Bloq. situación")["INACTIVE"] != "INACTIVE"
    # Sin evento: fuera de sesion_bd por cardinalidad (review de la parte Oracle)
    ren = [t for t in p[11]["transformations"] if t["id"] == "organize"][0]["options"]["renameByName"]
    assert "evento" not in ren
    assert _mapeos(p[11], "Programa")["-"] == "Fuera de LIBRA"
    assert _mapeos(p[12], "Origen")["B"] == "Matada desde U_BDBLQ"


def test_sesiones_leyendas_en_castellano():
    p = _paneles(SESIONES)
    estados = _nombres(p[14])
    for crudo in ("ACTIVE USER", "INACTIVE USER", "ACTIVE BACKGROUND"):
        assert crudo in estados and "ACTIVE" not in estados[crudo]
    clases = _nombres(p[9])
    for crudo in ("CPU", "User I/O", "System I/O", "Application", "Concurrency", "Commit", "Network",
                  "Configuration", "Administrative", "Cluster", "Queueing", "Scheduler", "Other"):
        assert crudo in clases, crudo


def test_almacenamiento_temp_aparte():
    p = _paneles(ALMACENAMIENTO)
    assert 'tipo!="TEMPORARY"' in _expr(p[1])
    temp = [x for x in p.values() if x["title"] == "Espacio temporal (TEMP)"]
    assert len(temp) == 1 and 'tipo="TEMPORARY"' in _expr(temp[0])
    assert _mapeos(p[2], "Tipo")["TEMPORARY"] == "Temporal (TEMP)"
    assert "LOB" in _mapeos(p[4], "Tipo")["LOBSEGMENT"]
    ids = [x["id"] for x in _json(ALMACENAMIENTO)["panels"]]
    assert len(ids) == len(set(ids))


def test_forms_cpu_en_porcentaje():
    p = _paneles(FORMS)
    for pid in (5, 8):
        assert _expr(p[pid]).startswith("100 * ")
        assert p[pid]["fieldConfig"]["defaults"]["unit"] == "percent"


def test_forms_sin_ip_del_puesto_ni_configuracion_vacia():
    p = _paneles(FORMS)
    for pid in (15, 16):
        assert "ip_cliente" not in json.dumps(p[pid])
    for pid in (25, 26):
        assert '| config_forms!="" [2m]' in _expr(p[pid])


def test_forms_top_ram_sobre_el_rango():
    e = _expr(_paneles(FORMS)[17])
    assert " and on (host, pid) topk(10, " in e and "[$__range]" in e


def test_forms_detalle_frmweb_legible():
    e = _expr(_paneles(FORMS)[18])
    assert "| line_format " in e and "pantallas:" in e and "conexiones a la BD:" in e


@pytest.mark.parametrize("pid", [4, 5])
def test_almacenamiento_lob_con_nombre_y_sin_perder_la_fila(pid):
    """Los LOB salen como TABLA.COLUMNA (LOB) por segmento_lob_info; sin el
    grant opcional de DBA_LOBS, con el nombre del segmento (or)."""
    e = _expr(_paneles(ALMACENAMIENTO)[pid])
    on = "on (database, propietario, segmento)"
    assert f"* {on} group_left (lob) oracledb_segmento_lob_info{{" in e
    assert f') or {on} label_replace(' in e and '"lob", "$1", "segmento", "(.*)")' in e
    if pid == 5:
        # Un solo topk, por fuera del or: con empates, dos topk eligen distinto
        assert e.startswith("topk(10, (") and e.count("topk(") == 1
        assert "(delta(" in e and "[24h]) > 0) *" in e


def test_almacenamiento_tabla_de_segmentos_muestra_el_nombre_legible():
    org = [t for t in _paneles(ALMACENAMIENTO)[4]["transformations"] if t["id"] == "organize"][0]["options"]
    assert org["excludeByName"]["segmento"] is True
    assert org["renameByName"]["lob"] == "Objeto"
