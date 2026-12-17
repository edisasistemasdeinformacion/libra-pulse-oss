# Enlaces de los dashboards de Oracle al informe Statspack de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from informe_statspack import RUTA_INFORME, Peticion, leer_peticion  # noqa: E402

DASHBOARDS = os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-oracle")

# Valores con los que Grafana sustituye las variables al pinchar
GRAFANA = {
    "${database:queryparam}": "var-database=libra",
    "${__field.labels.database}": "libra",  # BD de la serie pinchada
    "${__value.time}": "1797345850000",
    "${__from}": "1797340000000",
    "${__to}": "1797350000000",
}


def paneles(fichero):
    with open(os.path.join(DASHBOARDS, fichero), encoding="utf-8") as f:
        datos = json.load(f)

    def recorrer(lista):
        for p in lista:
            yield p
            yield from recorrer(p.get("panels", []))
    return {p["id"]: p for p in recorrer(datos["panels"])}


def peticion(url):
    """Lo que recibe el intermediario cuando Grafana abre `url`."""
    for variable, valor in GRAFANA.items():
        url = url.replace(variable, valor)
    partes = urlsplit(url)
    assert partes.path == RUTA_INFORME
    return leer_peticion(parse_qs(partes.query, keep_blank_values=True))


def de_statspack(enlaces):
    return [e for e in enlaces or [] if "/statspack/" in e["url"]]


@pytest.mark.parametrize("fichero,panel", [
    ("oracle-resumen.json", 7), ("oracle-resumen.json", 8), ("oracle-sql.json", 3)])
def test_dashboards_enlazan_statspack(fichero, panel):
    p = paneles(fichero)[panel]
    datos = p["fieldConfig"]["defaults"].get("links", [])
    hora = de_statspack(datos)
    rango = de_statspack(p.get("links"))
    assert [e["title"] for e in hora] == ["Informe Statspack de esta hora"]
    assert [e["title"] for e in rango] == ["Informe Statspack del rango"]
    assert all(e.get("targetBlank") for e in hora + rango)
    assert peticion(hora[0]["url"]) == Peticion("libra", 1797345850000, None, None)
    assert peticion(rango[0]["url"]) == Peticion("libra", None, 1797340000000, 1797350000000)


def test_dashboards_conservan_sus_enlaces():
    resumen = paneles("oracle-resumen.json")
    for panel in (7, 8):
        titulos = [e["title"] for e in resumen[panel]["links"]]
        assert titulos[0] == "¿Qué SQL está penalizando? (Oracle · SQL)"
    sql = paneles("oracle-sql.json")[3]["fieldConfig"]["defaults"]["links"]
    assert sql[0]["title"] == "Filtrar el dashboard por esta SQL"


def test_top_sql_separa_cada_sql_por_bd():
    p = paneles("oracle-sql.json")[3]
    objetivo = p["targets"][0]
    assert "sum by (database, sql_id)" in objetivo["expr"]
    assert objetivo["legendFormat"] == "{{sql_id}} · {{database}}"
    hora = de_statspack(p["fieldConfig"]["defaults"]["links"])[0]
    assert hora["url"] == ("/statspack/informe?var-database=${__field.labels.database}"
                           "&t=${__value.time}")
    url = hora["url"].replace("${__field.labels.database}", "libra_test")
    assert peticion(url) == Peticion("libra_test", 1797345850000, None, None)
    # El enlace del rango y el de filtrar por SQL siguen como estaban
    assert de_statspack(p["links"])[0]["url"] == (
        "/statspack/informe?${database:queryparam}&from=${__from}&to=${__to}")
    filtrar = p["fieldConfig"]["defaults"]["links"][0]["url"]
    assert filtrar.endswith("&${database:queryparam}&${esquema:queryparam}"
                            "&var-sql_id=${__field.labels.sql_id}")


def test_resumen_tiene_boton_de_cabecera_informe_statspack():
    with open(os.path.join(DASHBOARDS, "oracle-resumen.json"), encoding="utf-8") as f:
        enlaces = json.load(f)["links"]
    boton = [e for e in enlaces if e["title"] == "Informe Statspack"]
    assert len(boton) == 1
    boton = boton[0]
    assert boton["type"] == "link"
    assert boton["targetBlank"] is True
    assert boton["includeVars"] is False and boton["keepTime"] is False
    assert boton["url"] == "/statspack/informe?${database:queryparam}&from=${__from}&to=${__to}"
    assert peticion(boton["url"]) == Peticion("libra", None, 1797340000000, 1797350000000)


def test_wiki_explica_el_mensaje_nuevo_y_el_boton():
    with open(os.path.join(RAIZ, "wiki", "07-informe-statspack.md"), encoding="utf-8") as f:
        wiki = f.read()
    assert "| *La base de datos sigue generando un informe anterior* |" in wiki
    assert "botón **Informe Statspack**" in wiki


def test_nota_de_incidencias_enlaza_el_rango():
    contenido = paneles("oracle-incidencias.json")[6]["options"]["content"]
    url = "/statspack/informe?${database:queryparam}&from=${__from}&to=${__to}"
    assert f'href="{url}"' in contenido
    assert 'target="_blank"' in contenido
    assert peticion(url) == Peticion("libra", None, 1797340000000, 1797350000000)
    assert "U_BDINFO" in contenido
