# Tests de la navegación común entre dashboards y del dashboard Inicio.
# Ejecutar desde la raíz del repo:  python -m pytest tests/navegacion -q
import glob
import json
import os
import re

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
INICIO = os.path.join(PROV, "dashboards-inicio", "pulse-inicio.json")


def _cargar(ruta):
    with open(ruta, encoding="utf-8") as f:
        d = json.load(f)
    # Esquema v2 (LRS): uid en metadata.name y el resto en spec
    if "spec" in d and "metadata" in d:
        return d["metadata"]["name"], d["spec"]
    return d["uid"], d


def _dashboards():
    rutas = sorted(glob.glob(os.path.join(PROV, "dashboards*", "*.json")))
    assert rutas
    return rutas


def _nombre(ruta):
    return os.path.relpath(ruta, PROV).replace("\\", "/")


@pytest.mark.parametrize("ruta", _dashboards(), ids=_nombre)
def test_todos_llevan_la_navegacion_comun(ruta):
    _, d = _cargar(ruta)
    enlaces = d.get("links", [])
    # Los tres primeros son la navegación común; detrás puede haber enlaces propios
    # del dashboard (p. ej. "Configurar BD Oracle" en Oracle · Resumen)
    assert [e["title"] for e in enlaces[:3]] == ["Inicio", "Pulse", "Ayuda"]
    inicio, pulse, ayuda = enlaces[:3]
    assert inicio["type"] == "link" and inicio["url"] == "/d/pulse-inicio"
    assert pulse["type"] == "dashboards" and pulse["tags"] == ["pulse"] and pulse["asDropdown"]
    assert ayuda["type"] == "dashboards" and ayuda["tags"] == ["ayuda"] and ayuda["asDropdown"]


def test_oracle_resumen_enlaza_a_la_configuracion_de_bd():
    # El wizard de Oracle se abre desde la cabecera de Oracle · Resumen, detrás de la navegación común
    _, d = _cargar(os.path.join(PROV, "dashboards-oracle", "oracle-resumen.json"))
    propios = [(e["title"], e["type"], e["url"]) for e in d["links"][3:]]
    # Puede haber otros botones propios (p. ej. «Informe Statspack»)
    assert propios.count(("Configurar BD Oracle", "link", "/config/oracle/")) == 1


# Rutas que sirve Grafana; el resto (/config/, /statspack/...) son de nginx
_RUTA_GRAFANA = re.compile(r"^/(d|explore|a|alerting|dashboards|connections|admin|profile)(/|\?|$)")
_ENLACE_MD = re.compile(r"\]\((/[^)\s]*)\)")
_ENLACE_HTML = re.compile(r"<a\s[^>]*>", re.I)


def _enlaces_fuera_de_grafana(o, sitio=""):
    """(sitio, url, abre en otra pestaña) de los enlaces a rutas que no son de Grafana:
    enlaces del dashboard, de los paneles, de los campos y de los paneles de texto."""
    if isinstance(o, dict):
        url = o.get("url")
        if isinstance(url, str) and url.startswith("/") and not _RUTA_GRAFANA.match(url):
            yield sitio, url, o.get("targetBlank") is True
        contenido = o.get("content")
        if isinstance(contenido, str):
            for u in _ENLACE_MD.findall(contenido):
                if not _RUTA_GRAFANA.match(u):
                    yield sitio + ".content", u, False
            for a in _ENLACE_HTML.findall(contenido):
                m = re.search(r'href="(/[^"]*)"', a)
                if m and not _RUTA_GRAFANA.match(m.group(1)):
                    yield sitio + ".content", m.group(1), 'target="_blank"' in a
        for k, v in o.items():
            yield from _enlaces_fuera_de_grafana(v, f"{sitio}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _enlaces_fuera_de_grafana(v, f"{sitio}[{i}]")


@pytest.mark.parametrize("ruta", _dashboards(), ids=_nombre)
def test_enlaces_fuera_de_grafana_abren_en_otra_pestana(ruta):
    """Grafana abre los enlaces relativos dentro de su aplicación: /config/oracle/
    o /statspack/informe, que sirve nginx, salían como «Page not found»."""
    _, d = _cargar(ruta)
    for sitio, url, nueva_pestana in _enlaces_fuera_de_grafana(d):
        assert nueva_pestana, (sitio, url)


def test_hay_enlaces_fuera_de_grafana_que_comprobar():
    _, d = _cargar(os.path.join(PROV, "dashboards-oracle", "oracle-resumen.json"))
    urls = [u for _, u, _ in _enlaces_fuera_de_grafana(d)]
    assert "/config/oracle/" in urls and any(u.startswith("/statspack/") for u in urls)


@pytest.mark.parametrize("ruta", _dashboards(), ids=_nombre)
def test_etiqueta_pulse_salvo_en_la_ayuda(ruta):
    _, d = _cargar(ruta)
    tags = d.get("tags", [])
    if "dashboards-ayuda" in ruta:
        assert tags == ["ayuda"]
    else:
        assert "pulse" in tags


def test_inicio_enlaza_a_todos_los_dashboards():
    _, inicio = _cargar(INICIO)
    texto = json.dumps(inicio, ensure_ascii=False)
    enlazados = set(re.findall(r"/d/([a-z0-9-]+)", texto))
    for ruta in _dashboards():
        uid, _ = _cargar(ruta)
        if "dashboards-ayuda" in ruta and uid != "ayuda-inicio":
            continue  # a las páginas de ayuda se llega desde su inicio
        if uid == "pulse-inicio":
            continue
        assert uid in enlazados, f"Inicio no enlaza a {uid} ({_nombre(ruta)})"


def test_inicio_no_enlaza_a_dashboards_inexistentes():
    _, inicio = _cargar(INICIO)
    texto = json.dumps(inicio, ensure_ascii=False)
    existentes = {_cargar(r)[0] for r in _dashboards()}
    for uid in set(re.findall(r"/d/([a-z0-9-]+)", texto)):
        assert uid in existentes, f"Inicio enlaza a /d/{uid}, que no existe"


def test_inicio_muestra_sin_datos_en_lugar_de_no_data():
    _, inicio = _cargar(INICIO)
    stats = [p for p in inicio["panels"] if p["type"] == "stat"]
    assert stats
    for p in stats:
        expr = p["targets"][0]["expr"]
        assert expr.rstrip().endswith("or vector(-1)"), p["title"]
        mapeos = json.dumps(p["fieldConfig"]["defaults"]["mappings"], ensure_ascii=False)
        # LRS y Portal: -1 es que no envían datos a este Pulse, «No instalado»
        sin_datos = "No instalado" if p["title"].startswith(("LRS", "Portal")) else "Sin datos"
        assert '"-1"' in mapeos and sin_datos in mapeos, p["title"]
        assert p["fieldConfig"]["defaults"]["links"], f"{p['title']} sin enlace a su dashboard"


def test_inicio_tiene_provider_propio_sin_carpeta():
    with open(os.path.join(PROV, "dashboards", "dashboards.yaml"), encoding="utf-8") as f:
        texto = f.read()
    assert "path: /etc/grafana/provisioning/dashboards-inicio" in texto
    bloque = texto.split("name: inicio", 1)[1].split("- name:", 1)[0]
    assert 'folder: ""' in bloque


def test_dockerfile_copia_inicio():
    with open(os.path.join(RAIZ, "Dockerfile"), encoding="utf-8") as f:
        assert "configs/grafana/provisioning/dashboards-inicio/." in f.read()


def test_enlaces_con_variables_existen_en_el_destino():
    """Cada var-X de un enlace /d/<uid> existe como variable en ese dashboard
    (p. ej. Forms y Reports -> Oracle · Sesiones con var-maquina y var-pid)."""
    variables = {}
    textos = {}
    for ruta in _dashboards():
        uid, d = _cargar(ruta)
        variables[uid] = {v.get("name") for v in d.get("templating", {}).get("list", [])}
        textos[_nombre(ruta)] = json.dumps(d, ensure_ascii=False)
    faltan = []
    for nombre, texto in textos.items():
        for uid, resto in re.findall(r"/d/([\w-]+)/?([^\"\s]*)", texto):
            if uid not in variables:
                continue
            for var in re.findall(r"var-(\w+)=", resto):
                if var not in variables[uid]:
                    faltan.append(nombre + " -> " + uid + ": " + var)
    assert not faltan, faltan


def test_forms_y_reports_enlaza_a_sesiones_con_maquina_y_pid():
    _, d = _cargar(os.path.join(PROV, "dashboards-oracle", "oracle-sesiones.json"))
    nombres = {v["name"]: v for v in d["templating"]["list"]}
    for var in ("maquina", "pid"):
        assert nombres[var]["type"] == "textbox" and nombres[var]["query"] == "", var
    rutas = glob.glob(os.path.join(PROV, "dashboards*", "weblogic-forms-reports.json"))
    assert rutas
    texto = open(rutas[0], encoding="utf-8").read()
    assert "/d/oracle-sesiones" in texto and "var-maquina=" in texto and "var-pid=" in texto
