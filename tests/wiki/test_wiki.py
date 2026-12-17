# Tests de la wiki de ayuda (wiki/*.md -> dashboards de Grafana).
# Ejecutar desde la raíz del repo:  python -m pytest tests/wiki -q
import json
import os
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "tools"))

from generar_wiki import (  # noqa: E402
    DIR_SALIDA, ErrorWiki, diferencias, generar, slug_de,
)


def _escribir(tmp_path, nombre, texto):
    (tmp_path / nombre).write_text(texto, encoding="utf-8")


def test_los_json_del_repo_estan_al_dia():
    # Si falla: ejecutar python tools/generar_wiki.py y subir los JSON
    assert diferencias(generar()) == []


def test_provider_ayuda_en_dashboards_yaml():
    with open(os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards",
                           "dashboards.yaml"), encoding="utf-8") as f:
        texto = f.read()
    assert "folder: Ayuda" in texto
    assert "path: /etc/grafana/provisioning/dashboards-ayuda" in texto


def test_dockerfile_copia_los_dashboards_de_ayuda():
    with open(os.path.join(RAIZ, "Dockerfile"), encoding="utf-8") as f:
        texto = f.read()
    assert "configs/grafana/provisioning/dashboards-ayuda/." in texto


def test_slug_quita_el_numero_de_orden():
    assert slug_de("02-conectar-linux.md") == "conectar-linux"
    assert slug_de("inicio.md") == "inicio"


def test_pagina_genera_dashboard_con_panel_markdown(tmp_path):
    _escribir(tmp_path, "01-inicio.md", "# Inicio\n\nVer [Linux](ayuda:linux).\n")
    _escribir(tmp_path, "02-linux.md", "# Linux\n\nTexto.\n")
    salida = generar(str(tmp_path))
    assert sorted(salida) == ["ayuda-inicio.json", "ayuda-linux.json"]
    d = json.loads(salida["ayuda-inicio.json"])
    assert d["uid"] == "ayuda-inicio"
    assert d["title"] == "Inicio"
    assert d["tags"] == ["ayuda"]
    assert d["editable"] is False
    panel = d["panels"][0]
    assert panel["type"] == "text"
    assert panel["options"]["mode"] == "markdown"
    # El título no se repite y el enlace apunta al uid de la otra página
    assert "# Inicio" not in panel["options"]["content"]
    assert "[Linux](/d/ayuda-linux)" in panel["options"]["content"]


def test_enlace_a_pagina_inexistente_falla(tmp_path):
    _escribir(tmp_path, "01-inicio.md", "# Inicio\n\n[x](ayuda:no-existe)\n")
    with pytest.raises(ErrorWiki, match="no-existe"):
        generar(str(tmp_path))


def test_pagina_sin_titulo_falla(tmp_path):
    _escribir(tmp_path, "01-inicio.md", "Sin título\n")
    with pytest.raises(ErrorWiki, match="Título"):
        generar(str(tmp_path))


def test_paginas_repetidas_fallan(tmp_path):
    _escribir(tmp_path, "01-linux.md", "# A\n")
    _escribir(tmp_path, "02-linux.md", "# B\n")
    with pytest.raises(ErrorWiki, match="repetidas"):
        generar(str(tmp_path))


def test_crlf_da_el_mismo_resultado_que_lf(tmp_path):
    lf, crlf = tmp_path / "lf", tmp_path / "crlf"
    lf.mkdir()
    crlf.mkdir()
    (lf / "01-a.md").write_bytes(b"# A\n\nUno\ndos\n")
    (crlf / "01-a.md").write_bytes(b"# A\r\n\r\nUno\r\ndos\r\n")
    assert generar(str(lf)) == generar(str(crlf))


def test_diferencias_detecta_sobrantes_y_desactualizados(tmp_path):
    (tmp_path / "ayuda-vieja.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ayuda-a.json").write_text("distinto", encoding="utf-8")
    problemas = diferencias({"ayuda-a.json": "{}\n", "ayuda-b.json": "{}\n"}, str(tmp_path))
    assert problemas == ["sobra ayuda-vieja.json", "desactualizado ayuda-a.json", "falta ayuda-b.json"]


def test_dir_salida_es_el_del_provider():
    assert DIR_SALIDA.replace("\\", "/").endswith("configs/grafana/provisioning/dashboards-ayuda")
