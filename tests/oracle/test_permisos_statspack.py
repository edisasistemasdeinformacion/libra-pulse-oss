# Permisos del dashboard Oracle · Statspack en los scripts del usuario de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPTS = os.path.join(RAIZ, "docs", "oracle", "scripts")

VISTAS = ["v_$system_event", "v_$segstat", "v_$filestat", "v_$tempstat", "v_$datafile",
          "v_$tempfile", "v_$tablespace", "v_$latch", "v_$undostat", "v_$librarycache"]


def _bytes(fichero):
    with open(os.path.join(SCRIPTS, fichero), "rb") as f:
        return f.read()


def _texto(fichero):
    return _bytes(fichero).decode("cp1252")


def test_crear_usuario_concede_las_vistas_nuevas():
    texto = _texto("crear_usuario_pulse.sql")
    for vista in VISTAS:
        assert re.search(r"GRANT SELECT ON sys\." + re.escape(vista) + r"\s+TO &v_usuario;", texto), vista


def test_bloque_opcional_de_statspack_concede_sqltext_y_sql_summary():
    texto = _texto("crear_usuario_pulse.sql")
    bloque = texto[texto.index("-- Texto de las SQL desde Statspack"):]
    bloque = bloque[:bloque.index("\r\n/\r\n")]
    assert "FROM dba_tables t" in bloque and "t.owner = 'PERFSTAT'" in bloque
    for tabla in ("STATS$SQLTEXT", "STATS$SQL_SUMMARY"):
        assert f"'{tabla}'" in bloque
    assert "dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE)" in bloque
    assert "EXECUTE IMMEDIATE v_sentencia" in bloque
    assert "FOR r_tabla IN (SELECT t.table_name" in bloque  # 0048


def test_crear_usuario_cdb_concede_v_latch_en_el_contenedor_actual():
    texto = _texto("crear_usuario_pulse_cdb.sql")
    assert "GRANT SELECT ON sys.v_$latch     TO &v_usuario CONTAINER=CURRENT;" in texto


@pytest.mark.parametrize("fichero", ["crear_usuario_pulse.sql", "crear_usuario_pulse_cdb.sql"])
def test_script_en_windows_1252_con_crlf_y_sin_bom(fichero):
    b = _bytes(fichero)
    assert not b.startswith(b"\xef\xbb\xbf")
    assert b.count(b"\n") == b.count(b"\r\n")
    b.decode("cp1252")
    assert b"\xc3" not in b  # sin secuencias UTF-8 de vocales con tilde
    assert any(x > 127 for x in b)  # conserva sus tildes en Windows-1252
