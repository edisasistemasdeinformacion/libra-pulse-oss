# Tests del generador de configuración Oracle de Pulse (entornos compartidos).
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import re
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))
RUTA_TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")

from generar_config_oracle import (  # noqa: E402
    Base, leer_bases, validar, config_exporter,
)

YAML_3 = """databases:
  desa_latest:
    username: PULSE_MON
    password: "a#b:c"
    url: srv:1521/DESA_LATEST
    cdb: cdb1
    codigo_instalacion_erp: "110001:90527"
  # comentario
  cdb1:
    username: C##PULSE_MON
    password: x
    url: srv:1521/CDB
    tipo: cdb
    cdb: cdb1
"""


# ── Tarea 1: lectura, validación y config del exporter ───────────────────────

def test_leer_bases_resuelve_cdb_y_codigo():
    b = leer_bases(YAML_3)
    assert [(x.nombre, x.cdb, x.tipo, x.codigo) for x in b] == [
        ("desa_latest", "cdb1", "pdb", "110001:90527"),
        ("cdb1", "cdb1", "cdb", ""),
    ]


def test_sin_claves_nuevas_cdb_es_el_nombre():
    assert leer_bases("databases:\n  libra:\n    url: h:1/S\n")[0].cdb == "libra"


def test_crlf_igual_que_lf():
    assert leer_bases(YAML_3.replace("\n", "\r\n")) == leer_bases(YAML_3)


def test_validar_errores():
    assert validar([Base("a", "c", "otro", "")])
    assert validar([Base("a", "c", "cdb", ""), Base("b", "c", "cdb", "")])
    assert validar([]) == ["no hay bases de datos"]
    assert validar(leer_bases(YAML_3)) == []


def test_validar_labels_del_cliente():
    y = "databases:\n  a:\n    url: x\n    labels:\n      k: v\n"
    assert validar(leer_bases(y)) == ["a: la clave labels la pone Pulse"]


def test_config_exporter_quita_claves_y_pone_labels():
    out = config_exporter(YAML_3, leer_bases(YAML_3), "metrics: {}\n")
    assert "codigo_instalacion_erp" not in out and "tipo:" not in out
    assert "    cdb: cdb1" not in out
    assert '    password: "a#b:c"' in out
    assert ('    labels:\n      cdb: "cdb1"\n'
            '      libra_codigo_instalacion: "110001:90527"') in out
    assert out.rstrip().endswith("metrics: {}")
    assert out.count("    labels:") == 2
    assert "\r" not in config_exporter(YAML_3.replace("\n", "\r\n"),
                                       leer_bases(YAML_3), "metrics: {}\n")


# ── Tarea 2: catálogo por grupos ─────────────────────────────────────────────

from generar_config_oracle import lectores, catalogo  # noqa: E402


def _toml():
    with open(RUTA_TOML, encoding="utf-8") as f:
        return f.read()


def bloques(toml, context):
    """Texto de cada [[metric]] con ese context, en orden."""
    trozos = re.split(r"(?m)^\[\[metric\]\]", toml.replace("\r\n", "\n"))[1:]
    return [t for t in trozos
            if re.search(r'(?m)^context = "' + re.escape(context) + '"', t)]


def bloque(toml, context):
    b = bloques(toml, context)
    assert len(b) == 1, (context, len(b))
    return b[0]


def _databases(texto):
    m = re.search(r"(?m)^databases = (\[.*\])$", texto)
    return m.group(1) if m else None


def test_lectores_con_cdb():
    assert lectores(leer_bases(YAML_3)) == (["cdb1"], ["desa_latest"])


def test_lectores_sin_c_mayus():
    y = "databases:\n  a:\n    cdb: k\n  b:\n    cdb: k\n  suelta:\n    url: x\n"
    assert lectores(leer_bases(y)) == (["a", "suelta"], ["a", "b", "suelta"])


def test_solo_cdb_sin_pdb():
    y = "databases:\n  r:\n    tipo: cdb\n    cdb: r\n"
    assert lectores(leer_bases(y)) == (["r"], [])


def test_toml_limites_partido():
    procesos, sesiones = [re.search(r"(?m)^metricsdesc = .*$", x).group(0)
                          for x in bloques(_toml(), "limites")]
    assert "procesos_limite" in procesos and "sesiones" not in procesos
    assert "sesiones_limite" in sesiones and "procesos" not in sesiones


def test_catalogo_una_bd_igual_que_hoy():
    out = catalogo(_toml(), leer_bases("databases:\n  libra:\n    url: x\n"))
    assert "databases =" not in out


def test_catalogo_reparte():
    out = catalogo(_toml(), leer_bases(YAML_3))
    for ctx in ("instancia", "so", "so_tiempo", "memoria"):
        assert _databases(bloque(out, ctx)) == '["cdb1"]', ctx
    for ctx in ("top_sql", "sysstat", "bloqueo", "segmento", "sesion_cerrada"):
        assert _databases(bloque(out, ctx)) == '["desa_latest"]', ctx
    assert [_databases(b) for b in bloques(out, "limites")] == [
        '["cdb1"]', '["desa_latest"]']


def test_catalogo_pdb_vacio():
    out = catalogo(_toml(), leer_bases("databases:\n  r:\n    tipo: cdb\n    cdb: r\n"))
    assert _databases(bloque(out, "top_sql")) == "[]"
    assert _databases(bloque(out, "so")) is None


# ── Tarea 3: ficheros de alert.log y main ────────────────────────────────────

from generar_config_oracle import destinos_alert, main  # noqa: E402


def test_alert_con_cdb_solo_root():
    d = destinos_alert(leer_bases(YAML_3))
    assert [x["labels"]["__path__"] for x in d] == [
        "/data/oracle-exporter/alert/alert-cdb1.log"]
    assert d[0]["labels"]["job"] == "oracle-alert"
    assert d[0]["labels"]["libra_codigo_instalacion"] == ""


def test_alert_sin_cdb_uno_por_entrada():
    d = destinos_alert(leer_bases(
        "databases:\n  DESA-LATEST:\n    url: x\n    codigo_instalacion_erp: '1:2'\n"
        "  otra:\n    url: y\n"))
    assert [x["labels"]["__path__"].rsplit("/", 1)[1] for x in d] == [
        "alert-DESA-LATEST.log", "alert-otra.log"]
    assert d[0]["labels"]["cdb"] == "DESA-LATEST"
    assert d[0]["labels"]["libra_codigo_instalacion"] == "1:2"


def _args(tmp_path, yaml_txt):
    (tmp_path / "db.yaml").write_text(yaml_txt, encoding="utf-8")
    (tmp_path / "base.yaml").write_text(
        "metrics:\n  default: /opt/oracle-exporter/oracle-metrics.toml\n",
        encoding="utf-8")
    return [str(tmp_path / "db.yaml"), str(tmp_path / "base.yaml"), RUTA_TOML,
            str(tmp_path / "out"), str(tmp_path / "t.json")]


def test_destinos_sqltext_uno_por_pdb_sin_cdb():
    from generar_config_oracle import destinos_sqltext
    d = destinos_sqltext(leer_bases(YAML_3))
    assert d == [{"targets": ["localhost"], "labels": {
        "__path__": "/data/oracle-exporter/sqltext/sqltext-desa_latest.log",
        "job": "oracle-sqltext", "cdb": "cdb1",
        "libra_codigo_instalacion": leer_bases(YAML_3)[0].codigo,
        "database": "desa_latest"}}]


def test_main_escribe_destinos_sqltext(tmp_path):
    args = _args(tmp_path, YAML_3) + [str(tmp_path / "sqltext.json")]
    assert main(args) == 0
    d = json.loads((tmp_path / "sqltext.json").read_text(encoding="utf-8"))
    assert [x["labels"]["database"] for x in d] == ["desa_latest"]


def test_validar_nombre_repetido():
    # Lo rechazaba el wizard, pero no un oracle-databases.yaml editado a mano
    y = "databases:\n  a:\n    url: x\n  b:\n    url: y\n  a:\n    url: z\n"
    assert validar(leer_bases(y)) == [
        "a: nombre repetido; cada base de datos necesita un nombre distinto"]


def test_main_nombre_repetido_no_escribe(tmp_path):
    y = "databases:\n  a:\n    url: x\n  a:\n    url: z\n"
    assert main(_args(tmp_path, y)) == 2
    assert not (tmp_path / "out" / "config.yaml").exists()


def test_main_sin_sexto_argumento_sigue_funcionando(tmp_path):
    assert main(_args(tmp_path, YAML_3)) == 0
    assert main(_args(tmp_path, YAML_3)[:4]) == 1


def test_main_invalido_no_escribe(tmp_path):
    assert main(_args(tmp_path, "databases:\n  a:\n    tipo: otro\n")) == 2
    assert not (tmp_path / "out" / "config.yaml").exists()
    assert not (tmp_path / "t.json").exists()


def test_main_ok(tmp_path):
    assert main(_args(tmp_path, YAML_3)) == 0
    cfg = (tmp_path / "out" / "config.yaml").read_text(encoding="utf-8")
    ruta_toml = (tmp_path / "out" / "oracle-metrics.toml").as_posix()
    assert "  default: " + ruta_toml in cfg
    assert "/opt/oracle-exporter/oracle-metrics.toml" not in cfg
    assert 'databases = ["desa_latest"]' in (
        tmp_path / "out" / "oracle-metrics.toml").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "t.json").read_text(encoding="utf-8"))[0][
        "labels"]["cdb"] == "cdb1"


# ── Revisión final ───────────────────────────────────────────────────────────

YAML_4_8 = """databases:
    libra:
        username: PULSE_MON
        password: x
        url: h:1/LIBRA
        cdb: cdb1
        codigo_instalacion_erp: "1:1"
"""


def test_sangria_4_8():
    b = leer_bases(YAML_4_8)
    assert [(x.nombre, x.cdb, x.codigo) for x in b] == [("libra", "cdb1", "1:1")]
    out = config_exporter(YAML_4_8, b, "")
    assert "        labels:\n            cdb: \"cdb1\"" in out
    assert "        url: h:1/LIBRA" in out and "cdb: cdb1" not in out


def test_sangria_2_6():
    y = "databases:\n  libra:\n      username: U\n      url: h:1/L\n      cdb: c\n"
    b = leer_bases(y)
    assert b[0].cdb == "c"
    out = config_exporter(y, b, "")
    assert "      labels:\n          cdb: \"c\"" in out
    assert "      username: U" in out and "cdb: c\n" not in out


def test_tipo_cdb_sin_cdb_es_error():
    y = "databases:\n  root:\n    tipo: cdb\n"
    assert validar(leer_bases(y)) == ["root: tipo: cdb necesita la clave cdb"]


def test_bom_utf8(tmp_path):
    a = _args(tmp_path, YAML_3)
    (tmp_path / "db.yaml").write_bytes(b"\xef\xbb\xbf" + YAML_3.encode("utf-8"))
    assert main(a) == 0


# ── Informe Statspack: conexiones para el intermediario ──────────────────────

from generar_config_oracle import conexiones  # noqa: E402


def test_conexiones_lee_usuario_password_url():
    assert conexiones(YAML_3, leer_bases(YAML_3)) == [
        {"nombre": "desa_latest", "tipo": "pdb", "username": "PULSE_MON",
         "password": "a#b:c", "url": "srv:1521/DESA_LATEST"},
        {"nombre": "cdb1", "tipo": "cdb", "username": "C##PULSE_MON",
         "password": "x", "url": "srv:1521/CDB"},
    ]


def test_conexiones_deja_variables_sin_expandir():
    y = ("databases:\n  libra:\n    username: PULSE_MON\n"
         "    password: ${ORACLE_PW}\n    url: h:1521/S\n")
    assert conexiones(y, leer_bases(y))[0]["password"] == "${ORACLE_PW}"


def test_conexiones_sin_clave_queda_vacia():
    y = "databases:\n  libra:\n    url: h:1521/S\n"
    assert conexiones(y, leer_bases(y))[0]["username"] == ""


def test_conexiones_comillas_simples_dobladas():
    # En YAML, '' dentro de comillas simples es una comilla
    y = "databases:\n  libra:\n    password: 'it''s' # comentario\n"
    c = conexiones(y, leer_bases(y))[0]
    assert c["password"] == "it's"
    assert "error" not in c


def test_conexiones_valor_que_el_exporter_leeria_distinto():
    # Escapes de comillas dobles o indicadores de YAML: mejor no conectar que
    # entrar con otra contraseña y bloquear la cuenta
    for valor in ('"a\\nb"', '"a\\x41"', '"a\\', '"a\\"', "&ancla secreto", "*alias", "|", "!etiqueta x", "'sin cerrar"):
        y = f"databases:\n  libra:\n    username: PULSE_MON\n    password: {valor}\n"
        c = conexiones(y, leer_bases(y))[0]
        assert c["password"] == "", valor
        assert "password" in c["error"] and "comillas simples" in c["error"], valor
        assert c["username"] == "PULSE_MON"


def test_valor_entiende_las_comillas_de_yaml():
    from generar_config_oracle import _valor
    assert _valor(" 'it''s' # comentario") == "it's"
    assert _valor(" ''''") == "'"
    assert _valor(' "a\\\\b\\"c" # comentario') == 'a\\b"c'
    assert _valor(" sin # comentario") == "sin"


def test_conexiones_lee_los_escapes_que_escribe_el_wizard():
    # config_bd.py guarda entre comillas dobles escapando \\ y \\" (como YAML)
    for valor, esperado in (('"a\\\\b"', "a\\b"), ('"a\\"b"', 'a"b'),
                            ('"\\\\\\""', '\\"'), ('"x$$y\\\\"', "x$$y\\")):
        y = f"databases:\n  libra:\n    password: {valor}\n"
        c = conexiones(y, leer_bases(y))[0]
        assert c["password"] == esperado, valor
        assert "error" not in c, valor


def test_conexiones_lee_lo_que_guarda_el_wizard():
    from config_bd import _comillas
    from informe_statspack import expandir
    for clave in ("a\\b", 'a"b', "\\", "c:\\x\\\"y\"", "p@ss/w"):
        y = f"databases:\n  libra:\n    password: {_comillas(clave, True)}\n"
        c = conexiones(y, leer_bases(y))[0]
        assert "error" not in c, clave
        assert expandir(c["password"], {}) == clave


def test_conexiones_texto_despues_de_la_comilla_de_cierre():
    # YAML no lo acepta: el exporter no arrancaría o leería otra cosa
    for valor in ("'abc'def", "'abc' def", '"abc"def', "'abc'#pegado"):
        y = f"databases:\n  libra:\n    username: PULSE_MON\n    password: {valor}\n"
        c = conexiones(y, leer_bases(y))[0]
        assert c["password"] == "", valor
        assert "tiene texto después de la comilla de cierre" in c["error"], valor
    # Espacios y un comentario « #...» detrás sí valen
    for valor in ("'abc'   ", "'abc' # comentario", '"abc"\t# otro'):
        y = f"databases:\n  libra:\n    password: {valor}\n"
        c = conexiones(y, leer_bases(y))[0]
        assert c["password"] == "abc", valor
        assert "error" not in c, valor


def test_main_escribe_conexiones_json(tmp_path):
    assert main(_args(tmp_path, YAML_3)) == 0
    ruta = tmp_path / "out" / "conexiones.json"
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    assert [d["nombre"] for d in datos] == ["desa_latest", "cdb1"]
    if os.name == "posix":
        assert ruta.stat().st_mode & 0o777 == 0o600


def test_main_invalido_no_escribe_conexiones(tmp_path):
    assert main(_args(tmp_path, "databases:\n  a:\n    tipo: otro\n")) == 2
    assert not (tmp_path / "out" / "conexiones.json").exists()
