# Los paneles de Oracle filtran por la BD elegida ($database) y, donde la
# métrica trae el esquema, también por $esquema.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import glob
import json
import os
import re

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROVISIONING = os.path.join(RAIZ, "configs", "grafana", "provisioning")

# De la instancia (conexión al CDB): se filtran por $cdb, no por $database
DE_INSTANCIA = re.compile(
    r"oracledb_(instancia_|memoria_|so_|so_tiempo_|limites_procesos|latch_)")

# Métrica -> etiqueta con el esquema
ESQUEMA = [
    (re.compile(r"oracledb_invalidos_detalle_objetos$"), "propietario"),
    (re.compile(r"oracledb_jobs_fallidos_detalle_fallos$"), "propietario"),
    (re.compile(r"oracledb_segmento_bytes$"), "propietario"),
    (re.compile(r"oracledb_segmento_estadistica_valor$"), "propietario"),
    (re.compile(r"oracledb_top_sql_[a-z_]+$"), "esquema"),
    (re.compile(r"oracledb_sesiones_detalle_sesiones$"), "usuario"),
]

# Dashboards con la variable esquema
CON_ESQUEMA = {"oracle-resumen", "oracle-almacenamiento", "oracle-incidencias",
               "oracle-carga", "oracle-sql", "oracle-statspack"}

# Sin esquema a propósito: en Sesiones el bloqueador puede ser de otro usuario
# y filtrar lo escondería
SIN_ESQUEMA = {"oracle-sesiones"}

_SELECTOR = re.compile(r"(oracledb_[a-z_]+)(\{[^}]*\})?")


def _dashboards():
    for ruta in sorted(glob.glob(os.path.join(PROVISIONING, "dashboards*", "*.json"))):
        with open(ruta, encoding="utf-8") as f:
            yield ruta, json.load(f)


def _paneles(paneles):
    for p in paneles:
        yield p
        yield from _paneles(p.get("panels", []))


def _expresiones(d):
    """(sitio, expresión) de los paneles y de las variables de consulta."""
    for p in _paneles(d.get("panels", [])):
        for t in p.get("targets", []):
            if t.get("expr"):
                yield p.get("title"), t["expr"]
    for v in d.get("templating", {}).get("list", []):
        q = v.get("query")
        if isinstance(q, dict):
            q = q.get("query")
        if v.get("type") == "query" and q:
            yield "variable " + v["name"], q


def _variables(d):
    return {v["name"]: v for v in d.get("templating", {}).get("list", [])}


def _con_bd():
    return [(r, d) for r, d in _dashboards() if "database" in _variables(d)]


def _nombre(ruta):
    return os.path.splitext(os.path.basename(ruta))[0]


@pytest.mark.parametrize("ruta,d", _con_bd(), ids=lambda x: _nombre(x) if isinstance(x, str) else "")
def test_paneles_oracle_filtran_por_bd(ruta, d):
    """Todo panel con métricas oracledb_* filtra por $database (salvo las de instancia)."""
    for sitio, expr in _expresiones(d):
        if sitio.startswith("variable "):
            continue  # cdb, instalacion y database se encadenan entre sí
        for m in _SELECTOR.finditer(expr):
            metrica, sel = m.group(1), m.group(2) or ""
            if DE_INSTANCIA.match(metrica):
                assert 'cdb=~"$cdb"' in sel, (sitio, metrica)
                # Son de la instancia: el filtro de instalación las dejaría
                # vacías al elegir una instalación de otra conexión del CDB
                assert "libra_codigo_instalacion" not in sel, (sitio, metrica)
            else:
                assert 'database=~"$database"' in sel, (sitio, metrica)


@pytest.mark.parametrize("ruta,d", _con_bd(), ids=lambda x: _nombre(x) if isinstance(x, str) else "")
def test_metricas_con_esquema_filtran_por_esquema(ruta, d):
    for sitio, expr in _expresiones(d):
        for m in _SELECTOR.finditer(expr):
            for patron, etiqueta in ESQUEMA:
                if patron.match(m.group(1)):
                    assert _nombre(ruta) in CON_ESQUEMA | SIN_ESQUEMA, (sitio, m.group(1))
                    if _nombre(ruta) in SIN_ESQUEMA:
                        continue
                    assert etiqueta + '=~"$esquema"' in (m.group(2) or ""), (sitio, m.group(1))


@pytest.mark.parametrize("nombre", sorted(CON_ESQUEMA))
def test_variable_esquema(nombre):
    d = dict(_dashboards())[os.path.join(PROVISIONING, "dashboards-oracle", nombre + ".json")]
    nombres = list(_variables(d))
    v = _variables(d)["esquema"]
    # Después de database, de la que depende, y antes de las que dependen de ella
    assert nombres.index("esquema") == nombres.index("database") + 1
    assert v["multi"] and v["includeAll"]
    # Con All, «.*»: también casan las series sin esquema de la lista (top SQL con
    # esquema «-», sesiones de usuarios sin objetos...)
    assert v["allValue"] == ".*"
    assert v["current"]["value"] == "$__all"
    assert 'database=~"$database"' in v["query"]["query"]
    assert v["query"]["query"].endswith(", propietario)")


def test_indicadores_de_totales_salen_a_cero_y_no_sin_datos():
    """invalidos_detalle y jobs_fallidos_detalle llevan ignorezeroresult."""
    vistos = 0
    for ruta, d in _dashboards():
        for sitio, expr in _expresiones(d):
            assert "oracledb_invalidos_total" not in expr, (ruta, sitio)
            assert "oracledb_jobs_fallidos_total" not in expr, (ruta, sitio)
            if expr.startswith("sum(oracledb_invalidos_detalle_objetos") or \
               expr.startswith("sum(oracledb_jobs_fallidos_detalle_fallos"):
                assert expr.endswith(" or vector(0)"), (ruta, sitio)
                vistos += 1
    assert vistos == 3  # inválidos en Resumen y Almacenamiento; jobs en Incidencias


def test_enlaces_entre_dashboards_propagan_el_esquema():
    for ruta, d in _dashboards():
        texto = json.dumps(d, ensure_ascii=False)
        for url in re.findall(r'/d/([a-z0-9-]+)/\?([^"]*)', texto):
            destino, query = url
            if destino in CON_ESQUEMA and "${database:queryparam}" in query:
                assert "${esquema:queryparam}" in query, (_nombre(ruta), destino, query)
