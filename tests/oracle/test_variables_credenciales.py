# Variables de entorno en las credenciales de Oracle (hallazgos 4 y 6 de la
# revisión de seguridad del contenedor): solo una lista cerrada, y «Probar» con
# la contraseña guardada usa también la url y el usuario guardados.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ORACLE = os.path.join(RAIZ, "configs", "oracle")
sys.path.insert(0, ORACLE)

import generar_config_oracle  # noqa: E402
from config_bd import validar_entradas  # noqa: E402
from generar_config_oracle import (errores_variables, referencias,  # noqa: E402
                                   variable_permitida)
from informe_statspack import ErrorConfig, expandir  # noqa: E402
from test_servicio_config import (_escribir_dbs, bd, entorno, grafana,  # noqa: E402,F401
                                  guardar, peticion)

PROBAR = "/config/oracle/api/probar"
SECRETOS = ("GRAFANA_ADMIN_PASSWORD", "GRAFANA_HMAC_SECRET", "PULSE_SECRETO_INTERNO",
            "PULSE_SECRETO_OAUTH")


# ── Lista cerrada ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("nombre", ["ORACLE_LIBRA_PWD", "ORACLE_X", "PULSE_DESA_LATEST",
                                    "PULSE_DEMO_X", "PULSE_CDB1"])
def test_permitidas_por_defecto(nombre):
    assert variable_permitida(nombre, {})


def test_permitida_por_pulse_variables_bd():
    entorno = {"PULSE_VARIABLES_BD": "DB_PASS, OTRA_CLAVE"}
    assert variable_permitida("DB_PASS", entorno)
    assert variable_permitida("OTRA_CLAVE", entorno)
    assert not variable_permitida("DB_PASS", {})


@pytest.mark.parametrize("nombre", SECRETOS + (
    "GRAFANA_ADMIN_USER", "PULSE_SECRETO_NUEVO", "ORACLE_HMAC", "PULSE_TOKEN_X",
    "ORACLE_SECRETO", "MI_ADMIN_PASSWORD", "pulse_secreto_interno", "PULSE_VARIABLES_BD",
    "HOME", "PATH", "DB_PASS"))
def test_rechazadas_aunque_esten_en_la_lista(nombre):
    entorno = {"PULSE_VARIABLES_BD": ",".join(SECRETOS + (nombre,))}
    if nombre in ("HOME", "PATH", "DB_PASS"):
        # fuera de los prefijos: sin la lista no valen
        assert not variable_permitida(nombre, {})
    else:
        assert not variable_permitida(nombre, entorno)


def test_referencias_como_el_exporter():
    assert referencias("${A}x$B-$$C${A}") == ["A", "B"]
    assert referencias("a$$b") == []
    assert referencias("$1 $* ${}") == []
    assert referencias("pa$sw0rd") == ["sw0rd"]


# ── Al guardar ───────────────────────────────────────────────────────────────

def test_guardar_rechaza_un_secreto_de_pulse(entorno):
    puerto, r, _ = entorno
    st, _, cuerpo = guardar(puerto, [bd(password="${GRAFANA_ADMIN_PASSWORD}")])
    res = json.loads(cuerpo)
    assert st == 200 and res["ok"] is False
    assert any("${GRAFANA_ADMIN_PASSWORD}" in e and "PULSE_VARIABLES_BD" in e for e in res["errores"])
    assert not os.path.exists(r.dbs)


def test_guardar_admite_una_permitida(entorno):
    puerto, r, _ = entorno
    st, _, cuerpo = guardar(puerto, [bd(password="${ORACLE_LIBRA_PWD}")])
    assert st == 200 and json.loads(cuerpo)["ok"] is True, cuerpo


def test_validar_entradas_con_una_antigua_no_permitida():
    # Fichero de antes con ${DB_PASS}: no se guarda nada hasta que se permita
    e = {"nombre": "libra", "props": {"url": "h:1/S", "username": "U", "password": "${DB_PASS}"},
         "crudos": {"password": "${DB_PASS}"}}
    errores = validar_entradas([e], entorno={})
    assert len(errores) == 1 and "${DB_PASS}" in errores[0] and "PULSE_VARIABLES_BD" in errores[0]
    assert validar_entradas([e], entorno={"PULSE_VARIABLES_BD": "DB_PASS"}) == []


def test_validar_entradas_literal_con_dolar_no_es_variable():
    # Escrita en el navegador se guarda escapada ($$): no es una variable
    e = {"nombre": "libra", "props": {"url": "h:1/S", "username": "U", "password": "Abc${HOME}"}}
    assert validar_entradas([e], entorno={}) == []


# ── Al arrancar (generar_config_oracle) ──────────────────────────────────────

def _generar(tmp_path, password, monkeypatch, lista=None):
    dbs = tmp_path / "oracle-databases.yaml"
    dbs.write_text("databases:\n  libra:\n    username: PULSE_MON\n"
                   f"    password: {password}\n    url: h:1521/S\n", encoding="utf-8")
    if lista is None:
        monkeypatch.delenv("PULSE_VARIABLES_BD", raising=False)
    else:
        monkeypatch.setenv("PULSE_VARIABLES_BD", lista)
    salida = tmp_path / "salida"
    codigo = generar_config_oracle.main([
        str(dbs), os.path.join(ORACLE, "oracle-exporter-base.yaml"),
        os.path.join(ORACLE, "oracle-metrics.toml"), str(salida), str(tmp_path / "alert.json")])
    return codigo, salida


def test_arranque_con_una_permitida(tmp_path, monkeypatch, capsys):
    codigo, salida = _generar(tmp_path, "${PULSE_DESA_LATEST}", monkeypatch)
    assert codigo == 0 and (salida / "config.yaml").exists()


def test_arranque_con_una_antigua_no_permitida_avisa_en_el_log(tmp_path, monkeypatch, capsys):
    codigo, salida = _generar(tmp_path, "${DB_PASS}", monkeypatch)
    err = capsys.readouterr().err
    assert codigo == 2 and not (salida / "config.yaml").exists()
    assert "libra:" in err and "${DB_PASS}" in err and "PULSE_VARIABLES_BD" in err
    # Se arregla añadiéndola a PULSE_VARIABLES_BD
    codigo, salida = _generar(tmp_path, "${DB_PASS}", monkeypatch, lista="DB_PASS")
    assert codigo == 0


def test_arranque_rechaza_un_secreto_aunque_este_en_la_lista(tmp_path, monkeypatch, capsys):
    codigo, _ = _generar(tmp_path, "${PULSE_SECRETO_INTERNO}", monkeypatch,
                         lista="PULSE_SECRETO_INTERNO")
    assert codigo == 2 and "${PULSE_SECRETO_INTERNO}" in capsys.readouterr().err


def test_errores_variables_no_muestran_trozos_de_la_contrasena():
    # «Pa$sw0rd»: para el exporter, $sw0rd es una variable; el error no la nombra
    errores = errores_variables("databases:\n  libra:\n    password: Pa$sw0rd\n", {})
    assert len(errores) == 1 and "sw0rd" not in errores[0] and "$$" in errores[0]


def test_variables_en_url_y_usuario_tambien_cuentan():
    texto = "databases:\n  libra:\n    username: ${HOME}\n    url: ${GRAFANA_HMAC_SECRET}/S\n"
    errores = errores_variables(texto, {})
    assert len(errores) == 1 and "${HOME}" in errores[0] and "${GRAFANA_HMAC_SECRET}" in errores[0]


# ── Al expandir (informe Statspack y texto de las SQL) ───────────────────────

def test_expandir_rechaza_un_secreto_presente_en_el_entorno():
    with pytest.raises(ErrorConfig) as e:
        expandir("${PULSE_SECRETO_INTERNO}", {"PULSE_SECRETO_INTERNO": "abc"})
    assert "abc" not in e.value.detalle and "PULSE_VARIABLES_BD" in e.value.detalle


def test_expandir_permitida_y_extra():
    assert expandir("${ORACLE_LIBRA_PWD}", {"ORACLE_LIBRA_PWD": "x"}) == "x"
    assert expandir("${DB_PASS}", {"DB_PASS": "y", "PULSE_VARIABLES_BD": "DB_PASS"}) == "y"


# ── Al probar ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("variable", ["GRAFANA_ADMIN_PASSWORD", "PULSE_SECRETO_INTERNO"])
def test_probar_no_expande_un_secreto_guardado(entorno, monkeypatch, variable):
    # Un Admin de organización guarda ${GRAFANA_ADMIN_PASSWORD} a mano en el
    # fichero y pulsa «Probar»: no se conecta y el valor no aparece
    puerto, r, llamadas = entorno
    if variable != "PULSE_SECRETO_INTERNO":  # ese ya lo pone el fixture (lo exige el servicio)
        monkeypatch.setenv(variable, "valor-del-secreto")
    valor = os.environ[variable].encode("utf-8")
    _escribir_dbs(r, "${" + variable + "}")
    _, _, cuerpo = peticion(puerto, "POST", PROBAR, bd(password="", nombre_original="libra"))
    res = json.loads(cuerpo)
    assert res["ok"] is False and "${" + variable + "}" in res["error"]
    assert "PULSE_VARIABLES_BD" in res["error"]
    assert llamadas == [] and valor not in cuerpo


def test_probar_antigua_no_permitida_y_luego_permitida(entorno, monkeypatch):
    puerto, r, llamadas = entorno
    monkeypatch.setenv("DB_PASS", "clave")
    monkeypatch.delenv("PULSE_VARIABLES_BD", raising=False)
    _escribir_dbs(r, "${DB_PASS}")
    res = json.loads(peticion(puerto, "POST", PROBAR, bd(password="", nombre_original="libra"))[2])
    assert res["ok"] is False and "${DB_PASS}" in res["error"] and llamadas == []
    monkeypatch.setenv("PULSE_VARIABLES_BD", "DB_PASS")
    res = json.loads(peticion(puerto, "POST", PROBAR, bd(password="", nombre_original="libra"))[2])
    assert res["ok"] is True and llamadas[-1] == ("h:1521/S", "PULSE_MON", "clave")


# ── Hallazgo 6: con la contraseña guardada, la url y el usuario guardados ────

def test_probar_con_la_guardada_ignora_url_y_usuario_de_la_peticion(entorno):
    puerto, r, llamadas = entorno
    _escribir_dbs(r, "la-guardada")
    res = json.loads(peticion(puerto, "POST", PROBAR, bd(
        password="", nombre_original="libra", url="listener.atacante:1521/X", username="OTRO"))[2])
    assert llamadas == [("h:1521/S", "PULSE_MON", "la-guardada")]
    assert any("url y el usuario guardados" in a for a in res["avisos"])


def test_probar_con_la_guardada_y_los_mismos_datos_no_avisa(entorno):
    puerto, r, llamadas = entorno
    _escribir_dbs(r, "la-guardada")
    res = json.loads(peticion(puerto, "POST", PROBAR, bd(password="", nombre_original="libra"))[2])
    assert llamadas == [("h:1521/S", "PULSE_MON", "la-guardada")] and res["avisos"] == []


def test_probar_con_contrasena_escrita_usa_url_y_usuario_de_la_peticion(entorno):
    puerto, r, llamadas = entorno
    _escribir_dbs(r, "la-guardada")
    peticion(puerto, "POST", PROBAR, bd(password="nueva", url="otro:1521/Y", username="U2"))
    assert llamadas == [("otro:1521/Y", "U2", "nueva")]
