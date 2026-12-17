# Tests del intermediario del informe Statspack de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import base64
import json
import os
import re
import sys
from datetime import datetime, timezone

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from informe_statspack import (  # noqa: E402
    ErrorConfig, ErrorInforme, ErrorPeticion, HayQueElegir, Peticion,
    clasificar_error, decodificar_informe, elegir_base, elegir_snapshots,
    expandir, leer_peticion, parsear_listado, script_generar, script_listar,
)


def ms(texto):
    """Milisegundos UTC de 'YYYY-MM-DD HH:MM' (UTC)."""
    d = datetime.strptime(texto, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


# BD en UTC+1: el snapshot de las 10:00 locales es de las 09:00 UTC.
ARRANQUE = "2026-12-01 08:00:00"
LISTADO = f"""
Connected.
META|paquetes|1
META|esquema|LIBRA
META|desfase_s|3600
META|instancia|1
SNAP|111|10|2026-12-15 09:00:00|{ARRANQUE}
SNAP|111|11|2026-12-15 10:00:00|{ARRANQUE}
SNAP|111|12|2026-12-15 11:00:00|{ARRANQUE}
"""

PULSE = {"nombre": "libra", "tipo": "pdb", "username": "PULSE_MON",
         "password": "p@ss/w", "url": "h:1521/S"}


def punto(t):
    return Peticion("libra", t, None, None)


def rango(desde, hasta):
    return Peticion("libra", None, desde, hasta)


# ── expandir ─────────────────────────────────────────────────────────────────

def test_expandir_variable_y_dolar_doble():
    assert expandir("${ORACLE_PW}", {"ORACLE_PW": "secreto"}) == "secreto"
    assert expandir("a$$b", {}) == "a$b"
    assert expandir("sin variables", {}) == "sin variables"


def test_expandir_variable_sin_definir():
    with pytest.raises(ErrorConfig):
        expandir("${NO_EXISTE}", {})


def test_expandir_como_el_exporter():
    # El exporter pasa el fichero entero por os.Expand de Go, con $$ = $
    entorno = {"ORACLE_PW": "secreto", "ORACLE_A": "1"}
    assert expandir("x$ORACLE_PW-y", entorno) == "xsecreto-y"
    assert expandir("${$}", {}) == "$"
    assert expandir("a$%b", {}) == "a$%b"
    assert expandir("acaba en $", {}) == "acaba en $"
    assert expandir("${ORACLE_A}${ORACLE_A}", entorno) == "11"


def test_expandir_dolar_de_una_variable_sin_definir():
    # pa$ss: el exporter lee la variable «ss»; sin definir, no se intenta entrar
    for valor in ("pa$ss", "abc$1", "x${NO}"):
        with pytest.raises(ErrorConfig) as e:
            expandir(valor, {})
        assert "$$" in e.value.detalle


def test_expandir_sintaxis_no_valida():
    # Go se come «${» sin cerrar y «${}»: otra contraseña distinta de la escrita
    for valor in ("a${b", "a${}"):
        with pytest.raises(ErrorConfig):
            expandir(valor, {})


# ── leer_peticion ────────────────────────────────────────────────────────────

def test_leer_peticion_punto():
    assert leer_peticion({"var-database": ["libra"], "t": ["1765789200000"]}) == \
        Peticion("libra", 1765789200000, None, None)


def test_leer_peticion_rango():
    p = leer_peticion({"database": ["libra"], "from": ["1000"], "to": ["2000"]})
    assert p == Peticion("libra", None, 1000, 2000)


def test_leer_peticion_all_o_varias_sin_bd():
    assert leer_peticion({"var-database": ["$__all"], "t": ["1"]}).database is None
    assert leer_peticion({"var-database": ["a", "b"], "t": ["1"]}).database is None
    assert leer_peticion({"t": ["1"]}).database is None


def test_leer_peticion_guarda_las_bases_elegidas():
    assert leer_peticion({"var-database": ["b", "a"], "t": ["1"]}).bases == ("a", "b")
    assert leer_peticion({"var-database": ["$__all"], "t": ["1"]}).bases == ()
    assert leer_peticion({"var-database": ["a"], "t": ["1"]}).bases == ()


def test_leer_peticion_invalida():
    for q in ({}, {"t": ["abc"]}, {"from": ["5"]}, {"from": ["5"], "to": ["5"]}):
        with pytest.raises(ErrorPeticion):
            leer_peticion(q)


# ── elegir_base ──────────────────────────────────────────────────────────────

CONEXIONES = [PULSE, {"nombre": "cdb1", "tipo": "cdb", "username": "C##PULSE_MON",
                      "password": "x", "url": "h:1521/CDB"}]


def test_elegir_base_explicita_y_unica():
    assert elegir_base(punto(1), CONEXIONES) is PULSE
    assert elegir_base(Peticion(None, 1, None, None), CONEXIONES) is PULSE


def test_elegir_base_desconocida_o_cdb():
    for nombre in ("otra", "cdb1"):
        with pytest.raises(ErrorPeticion):
            elegir_base(Peticion(nombre, 1, None, None), CONEXIONES)


def test_elegir_base_varias_hay_que_elegir():
    dos = CONEXIONES + [dict(PULSE, nombre="libra_test")]
    with pytest.raises(HayQueElegir) as e:
        elegir_base(Peticion(None, 1, None, None), dos)
    assert e.value.nombres == ["libra", "libra_test"]


def test_elegir_base_solo_entre_las_elegidas():
    tres = CONEXIONES + [dict(PULSE, nombre="libra_test"), dict(PULSE, nombre="libra_otra")]
    with pytest.raises(HayQueElegir) as e:
        elegir_base(Peticion(None, 1, None, None, ("libra_otra", "libra_test")), tres)
    assert e.value.nombres == ["libra_test", "libra_otra"]
    # Si de las elegidas solo una es de LIBRA, va directa
    assert elegir_base(Peticion(None, 1, None, None, ("cdb1", "libra")), tres) is PULSE
    with pytest.raises(ErrorPeticion):
        elegir_base(Peticion(None, 1, None, None, ("cdb1", "otra")), tres)


# ── scripts de sqlplus ───────────────────────────────────────────────────────

def test_script_listar_conecta_sin_eco_con_password_entre_comillas():
    s = script_listar(PULSE, {}, 1000, 2000)
    conexion = s.index('CONNECT PULSE_MON/"p@ss/w"@h:1521/S')
    assert s.index("SET ECHO OFF") < conexion
    assert s.index("SET DEFINE OFF") < conexion
    assert "c_inicio_ms CONSTANT NUMBER := 1000;" in s
    assert "c_fin_ms    CONSTANT NUMBER := 2000;" in s


def test_script_listar_sigue_las_reglas_plsql_de_edisa():
    s = script_listar(PULSE, {}, 1000, 2000)
    assert "AND ROWNUM <= 2" in s                       # 0013: sin contar de más
    assert "'META|paquetes|' || TO_CHAR(v_paquetes)" in s  # 0034
    assert "dbms_assert.enquote_name(str => v_esquema, capitalize => FALSE)" in s  # 0039
    assert "listar_snapshots(p_dias_atras => :dias)" in s  # 0039
    assert "EXECUTE IMMEDIATE v_sentencia" in s           # 0052
    assert "BULK COLLECT INTO" in s and "FETCH" not in s  # 0048/0049


def test_cabecera_publica_para_otros_recolectores():
    from informe_statspack import cabecera
    s = cabecera(PULSE, {})
    assert s.index("SET DEFINE OFF") < s.index('CONNECT PULSE_MON/"p@ss/w"@h:1521/S')
    assert script_listar(PULSE, {}, 1, 2).startswith(s)


def test_script_listar_expande_la_password():
    s = script_listar(dict(PULSE, password="${ORACLE_PW}"), {"ORACLE_PW": "x$y"}, 1, 2)
    assert 'CONNECT PULSE_MON/"x$y"@h:1521/S' in s


def test_script_rechaza_password_con_comillas_o_vacia():
    for pw in ('a"b', "", "a\nb"):
        with pytest.raises(ErrorConfig):
            script_listar(dict(PULSE, password=pw), {}, 1, 2)


def test_password_con_comilla_doble_explica_que_oracle_no_la_admite():
    with pytest.raises(ErrorConfig) as e:
        script_listar(dict(PULSE, password='a"b'), {}, 1, 2)
    assert "Oracle no admite comillas dobles" in e.value.detalle


def test_password_con_barra_invertida_se_usa_tal_cual():
    s = script_listar(dict(PULSE, password="a\\b$$c"), {}, 1, 2)
    assert 'CONNECT PULSE_MON/"a\\b$c"@h:1521/S' in s


def test_script_generar_llama_al_paquete_del_esquema():
    s = script_generar(PULSE, {}, "LIBRA", 111, 1, 11, 12)
    assert ("\"LIBRA\".pkg_sp_awr_report.generar_informe(p_dbid => 111, "
            "p_instance_nr => 1, p_begin_snap => 11, p_end_snap => 12)") in s
    assert "NLS_NUMERIC_CHARACTERS = ',.'" in s
    assert "'FIN|' || TO_CHAR(v_total)" in s                       # 0034
    assert "dbms_lob.converttoblob(dest_lob => v_blob, src_clob => v_informe" in s  # 0039


def test_script_generar_marca_su_sesion_antes_del_informe():
    s = script_generar(PULSE, {}, "LIBRA", 111, 1, 11, 12)
    marca = s.index("dbms_application_info.set_module(module_name => 'PULSE_STATSPACK', "
                    "action_name => NULL);")
    assert marca < s.index("pkg_sp_awr_report.generar_informe(")


def test_script_listar_mira_si_sigue_un_informe_anterior():
    s = script_listar(PULSE, {}, 1000, 2000)
    assert "FROM v$session ses" in s
    assert "ses.module = 'PULSE_STATSPACK'" in s
    assert "ses.status = 'ACTIVE'" in s
    assert "ses.username = USER" in s
    assert "AND ROWNUM = 1" in s                              # 0013
    assert "'META|ocupada|' || TO_CHAR(v_ocupada)" in s        # 0034


def test_script_generar_rechaza_esquema_raro():
    with pytest.raises(ErrorInforme):
        script_generar(PULSE, {}, 'LIB"RA', 1, 1, 1, 2)


# ── parsear_listado ──────────────────────────────────────────────────────────

def test_parsear_listado():
    lst = parsear_listado(LISTADO)
    assert (lst.paquetes, lst.esquema, lst.desfase_s, lst.instancia) == (1, "LIBRA", 3600, 1)
    assert [s.snap_id for s in lst.snapshots] == [10, 11, 12]
    assert lst.snapshots[0].ms == ms("2026-12-15 08:00")
    assert lst.snapshots[0].hora == "15-12-2026 09:00"


# ── elegir_snapshots ─────────────────────────────────────────────────────────

def ids(par):
    return tuple(s.snap_id for s in par)


def test_elegir_snapshots_punto_entre_dos():
    assert ids(elegir_snapshots(parsear_listado(LISTADO), punto(ms("2026-12-15 09:37")))) == (11, 12)


def test_elegir_snapshots_punto_justo_en_un_snapshot():
    assert ids(elegir_snapshots(parsear_listado(LISTADO), punto(ms("2026-12-15 09:00")))) == (10, 11)


def test_elegir_snapshots_punto_sin_posterior():
    with pytest.raises(ErrorInforme) as e:
        elegir_snapshots(parsear_listado(LISTADO), punto(ms("2026-12-15 10:30")))
    assert "15-12-2026 11:00" in e.value.detalle


def test_elegir_snapshots_punto_sin_anterior():
    with pytest.raises(ErrorInforme):
        elegir_snapshots(parsear_listado(LISTADO), punto(ms("2026-12-15 07:30")))


def test_elegir_snapshots_reinicio_entre_medias():
    reinicio = LISTADO.replace(f"12|2026-12-15 11:00:00|{ARRANQUE}",
                               "12|2026-12-15 11:00:00|2026-12-15 10:30:00")
    with pytest.raises(ErrorInforme) as e:
        elegir_snapshots(parsear_listado(reinicio), punto(ms("2026-12-15 09:37")))
    assert "reinici" in e.value.titulo


def test_elegir_snapshots_rango():
    assert ids(elegir_snapshots(parsear_listado(LISTADO),
                                rango(ms("2026-12-15 08:30"), ms("2026-12-15 09:30")))) == (10, 12)


def test_elegir_snapshots_rango_mas_amplio_que_los_snapshots():
    assert ids(elegir_snapshots(parsear_listado(LISTADO),
                                rango(ms("2026-12-14 00:00"), ms("2026-12-16 00:00")))) == (10, 12)


def test_elegir_snapshots_rango_con_un_solo_snapshot():
    uno = "\n".join(x for x in LISTADO.splitlines() if not x.startswith(("SNAP|111|11", "SNAP|111|12")))
    with pytest.raises(ErrorInforme):
        elegir_snapshots(parsear_listado(uno), rango(ms("2026-12-15 07:00"), ms("2026-12-15 12:00")))


def test_elegir_snapshots_usa_el_dbid_mas_reciente():
    viejo = LISTADO.replace("META|instancia|1",
                            f"META|instancia|1\nSNAP|999|5|2026-12-15 09:30:00|{ARRANQUE}")
    assert ids(elegir_snapshots(parsear_listado(viejo), punto(ms("2026-12-15 08:20")))) == (10, 11)


def test_elegir_snapshots_sin_snapshots():
    vacio = "\n".join(x for x in LISTADO.splitlines() if not x.startswith("SNAP|"))
    with pytest.raises(ErrorInforme):
        elegir_snapshots(parsear_listado(vacio), punto(ms("2026-12-15 09:37")))


# ── decodificar_informe ──────────────────────────────────────────────────────

def salida_informe(datos, trozo=4500):
    lineas = ["B64|" + base64.b64encode(datos[i:i + trozo]).decode()
              for i in range(0, len(datos), trozo)]
    return "\n".join(lineas + [f"FIN|{len(datos)}", ""])


HTML = ("<html><body>Sesión ñ " + "x" * 9000 + "</body></html>").encode("utf-8")


def test_decodificar_informe_en_trozos():
    assert decodificar_informe(salida_informe(HTML)) == HTML


def test_decodificar_informe_incompleto():
    for salida in (salida_informe(HTML).replace(f"FIN|{len(HTML)}", ""),
                   salida_informe(HTML).replace(f"FIN|{len(HTML)}", "FIN|5")):
        with pytest.raises(ErrorInforme):
            decodificar_informe(salida)


def test_decodificar_informe_base64_corrupto():
    for corrupta in ("B64|abc", "B64|a!b@c#d$", "B64|=AAA"):
        salida = corrupta + "\n" + salida_informe(HTML)
        with pytest.raises(ErrorInforme) as e:
            decodificar_informe(salida)
        assert e.value.estado == 502
        assert e.value.titulo == "El informe llegó incompleto"


def test_decodificar_informe_no_ascii_o_fin_danado():
    # sqlplus se lee con errors="replace": un byte raro llega como U+FFFD
    for salida in ("B64|ab\ufffdd\n" + salida_informe(HTML),
                   salida_informe(HTML).replace(f"FIN|{len(HTML)}", "FIN|12\ufffd")):
        with pytest.raises(ErrorInforme) as e:
            decodificar_informe(salida)
        assert e.value.estado == 502


def test_servicio_informe_danado_da_502_y_no_500(tmp_path):
    falso = FalsoSqlplus(informe="B64|ab\ufffdd\n" + salida_informe(HTML))
    r = servicio(tmp_path, ejecutar=falso).atender(URL_PUNTO)
    assert r.estado == 502
    assert "El informe llegó incompleto" in r.cuerpo.decode("utf-8")


# ── clasificar_error ─────────────────────────────────────────────────────────

def test_clasificar_error_mensaje_de_libra():
    e = clasificar_error("ORA-20100: Los snapshots no son comparables#<LIBERR>#SP-NOCOMP"
                         "#<fcmsg>##<fcodex>##<itl>#\nORA-06512: at line 5")
    assert "Los snapshots no son comparables" in e.detalle
    assert "LIBERR" not in e.detalle


def test_clasificar_error_statspack_no_disponible_sin_texto():
    e = clasificar_error("ORA-20100: #<LIBERR>#SP-SPNODISP#<fcmsg>##<fcodex>##<itl>#")
    assert "Statspack" in e.titulo
    assert "pk_libra_compila" in e.detalle


def test_clasificar_error_credenciales_y_conexion():
    assert "contraseña" in clasificar_error("ERROR:\nORA-01017: invalid username/password").detalle
    assert "conectar" in clasificar_error("ORA-12541: TNS:no listener").titulo


def test_clasificar_error_desconocido_muestra_la_linea():
    e = clasificar_error("SP2-0640: Not connected")
    assert "SP2-0640" in e.detalle


# ── Servicio HTTP (Tarea 3) ──────────────────────────────────────────────────

import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

from informe_statspack import Servicio, crear_servidor  # noqa: E402


class FalsoSqlplus:
    """Sustituye a sqlplus: responde al paso 1 y al paso 2 con salidas fijas."""

    def __init__(self, listado=LISTADO, informe=None):
        self.listado = listado
        self.informe = salida_informe(HTML) if informe is None else informe
        self.scripts = []

    def __call__(self, script, timeout):
        self.scripts.append(script)
        if "listar_snapshots" in script:
            return 0, self.listado
        return 0, self.informe

    def generaciones(self):
        return sum("generar_informe" in s for s in self.scripts)


def con_error(texto):
    return lambda script, timeout: (1, texto)


def servicio(tmp_path, conexiones=None, ejecutar=None, **kw):
    ruta = tmp_path / "conexiones.json"
    ruta.write_text(json.dumps(conexiones or [PULSE]), encoding="utf-8")
    return Servicio(str(ruta), ejecutar or FalsoSqlplus(), {}, **kw)


URL_PUNTO = f"/statspack/informe?var-database=libra&t={ms('2026-12-15 09:37')}"


def test_servicio_devuelve_el_informe(tmp_path):
    r = servicio(tmp_path).atender(URL_PUNTO)
    assert r.estado == 200
    assert r.cuerpo == HTML
    assert r.cabeceras["Content-Type"] == "text/html; charset=utf-8"
    assert "sandbox" in r.cabeceras["Content-Security-Policy"]
    assert 'filename="statspack_libra_12_11.html"' in r.cabeceras["Content-Disposition"]


def test_servicio_cachea_el_informe(tmp_path):
    falso = FalsoSqlplus()
    s = servicio(tmp_path, ejecutar=falso)
    assert s.atender(URL_PUNTO).cuerpo == s.atender(URL_PUNTO).cuerpo == HTML
    assert falso.generaciones() == 1


def test_servicio_pagina_para_elegir_la_bd(tmp_path):
    falso = FalsoSqlplus()
    dos = [PULSE, dict(PULSE, nombre="libra_test")]
    r = servicio(tmp_path, dos, falso).atender("/statspack/informe?var-database=$__all&t=123")
    cuerpo = r.cuerpo.decode("utf-8")
    assert r.estado == 200
    assert "var-database=libra_test&amp;t=123" in cuerpo
    assert falso.scripts == []


def test_servicio_pagina_para_elegir_solo_ofrece_las_elegidas(tmp_path):
    tres = [PULSE, dict(PULSE, nombre="libra_test"), dict(PULSE, nombre="libra_otra")]
    r = servicio(tmp_path, tres).atender(
        "/statspack/informe?var-database=libra&var-database=libra_otra&t=123")
    cuerpo = r.cuerpo.decode("utf-8")
    assert "var-database=libra&amp;t=123" in cuerpo
    assert "var-database=libra_otra&amp;t=123" in cuerpo
    assert "libra_test" not in cuerpo


def test_servicio_no_lanza_otro_informe_si_la_bd_sigue_con_el_anterior(tmp_path):
    falso = FalsoSqlplus(LISTADO + "META|ocupada|1\n")
    r = servicio(tmp_path, ejecutar=falso).atender(URL_PUNTO)
    assert r.estado == 503
    assert "sigue generando un informe anterior" in r.cuerpo.decode("utf-8")
    assert falso.generaciones() == 0


def test_servicio_da_el_informe_de_cache_aunque_la_bd_siga_ocupada(tmp_path):
    falso = FalsoSqlplus(LISTADO + "META|ocupada|0\n")
    s = servicio(tmp_path, ejecutar=falso)
    assert s.atender(URL_PUNTO).estado == 200
    falso.listado = LISTADO + "META|ocupada|1\n"
    r = s.atender(URL_PUNTO)
    assert r.estado == 200 and r.cuerpo == HTML
    assert falso.generaciones() == 1


def test_servicio_sin_paquete_pide_el_grant(tmp_path):
    r = servicio(tmp_path, ejecutar=FalsoSqlplus("META|paquetes|0\n")).atender(URL_PUNTO)
    assert r.estado == 503
    assert "GRANT EXECUTE" in r.cuerpo.decode("utf-8")


def test_servicio_error_de_sqlplus_escapado(tmp_path):
    r = servicio(tmp_path, ejecutar=con_error("ORA-12541: TNS:no listener <b>x</b>")).atender(URL_PUNTO)
    cuerpo = r.cuerpo.decode("utf-8")
    assert r.estado == 502
    assert "&lt;b&gt;x" in cuerpo and "<b>x" not in cuerpo


def test_servicio_no_muestra_la_password(tmp_path):
    r = servicio(tmp_path, ejecutar=con_error("SP2-0306: Invalid option p@ss/w")).atender(URL_PUNTO)
    assert "p@ss/w" not in r.cuerpo.decode("utf-8")


def test_servicio_conexion_que_no_sirve_no_llama_a_sqlplus(tmp_path):
    falso = FalsoSqlplus()
    mala = dict(PULSE, password="", error="Revisa password de «libra»: escapes de YAML.")
    r = servicio(tmp_path, [mala], falso).atender(URL_PUNTO)
    assert r.estado == 503
    assert "Revisa password de «libra»: escapes de YAML." in r.cuerpo.decode("utf-8")
    assert falso.scripts == []


def test_servicio_variable_sin_definir_no_llama_a_sqlplus(tmp_path):
    falso = FalsoSqlplus()
    r = servicio(tmp_path, [dict(PULSE, password="${NO_EXISTE}")], falso).atender(URL_PUNTO)
    assert r.estado == 503
    assert falso.scripts == []


def test_servicio_no_reintenta_tras_usuario_o_contrasena_incorrectos(tmp_path):
    # Cada intento fallido cuenta para FAILED_LOGIN_ATTEMPTS: unos clics más y
    # la cuenta se bloquea, y con ella el exporter
    llamadas = []

    def ejecutar(script, timeout):
        llamadas.append(script)
        return 1, "ERROR:\nORA-01017: invalid username/password; logon denied"
    s = servicio(tmp_path, ejecutar=ejecutar)
    primera, segunda = s.atender(URL_PUNTO), s.atender(URL_PUNTO)
    assert primera.estado == segunda.estado == 502
    assert len(llamadas) == 1
    assert "reinicie" in segunda.cuerpo.decode("utf-8")


def test_servicio_sin_conexiones(tmp_path):
    r = Servicio(str(tmp_path / "no.json"), FalsoSqlplus(), {}).atender(URL_PUNTO)
    assert r.estado == 503
    assert "Oracle" in r.cuerpo.decode("utf-8")


def test_servicio_ruta_desconocida_y_peticion_invalida(tmp_path):
    s = servicio(tmp_path)
    assert s.atender("/statspack/otra").estado == 404
    assert s.atender("/statspack/informe?var-database=libra").estado == 400


def test_servicio_ocupado(tmp_path):
    s = servicio(tmp_path, espera=0.01)
    with s.cerrojo:
        r = s.atender(URL_PUNTO)
    assert r.estado == 503
    assert "otro informe" in r.cuerpo.decode("utf-8")


def test_servidor_http_sirve_el_informe(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSE_SECRETO_INTERNO", "s3cr3t0")
    srv = crear_servidor(servicio(tmp_path), "127.0.0.1", 0)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{URL_PUNTO}",
                                     headers={"X-Pulse-Interno": "s3cr3t0"})
        with urllib.request.urlopen(req) as r:
            assert r.status == 200
            assert r.read() == HTML
            assert "sandbox" in r.headers["Content-Security-Policy"]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("entorno,cabecera", [("s3cr3t0", None), ("s3cr3t0", "otro"),
                                              ("s3cr3t0", ""), ("", ""), ("", "s3cr3t0")])
def test_servidor_http_sin_el_secreto_de_nginx_403(tmp_path, monkeypatch, entorno, cabecera):
    # Solo nginx, tras comprobar el permiso, añade el secreto: una petición que Grafana
    # haga por su cuenta a 127.0.0.1:8688 (redirección de un webhook) no genera informes
    monkeypatch.setenv("PULSE_SECRETO_INTERNO", entorno)
    falso = FalsoSqlplus()
    srv = crear_servidor(servicio(tmp_path, ejecutar=falso), "127.0.0.1", 0)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        cab = {} if cabecera is None else {"X-Pulse-Interno": cabecera}
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{URL_PUNTO}", headers=cab)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 403
        e.value.close()
        assert falso.scripts == []
    finally:
        srv.shutdown()
        srv.server_close()


# ── Puerto del servicio ──────────────────────────────────────────────────────

# Puertos locales de otros programas del contenedor, también de ramas aún sin
# integrar: 8687 es de pulse-oauth (servidor OAuth del MCP) y 9180 de pulse-config
PUERTOS_AJENOS = {3000: "Grafana", 3100: "nginx (push a Loki)", 3101: "Loki", 9096: "Loki (gRPC)", 3200: "Tempo",
                  14317: "Tempo (OTLP)", 14318: "Tempo (OTLP)", 4317: "Alloy (OTLP)",
                  4318: "Alloy (OTLP)", 12345: "Alloy", 9090: "Prometheus",
                  9093: "Alertmanager", 9161: "oracledb_exporter", 8686: "mcp-grafana",
                  8687: "pulse-oauth", 9180: "pulse-config"}


def test_puerto_del_informe_es_el_de_nginx_y_no_choca_con_otro_servicio():
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    bloque = re.search(r"location /statspack/ \{.*?\n    \}", entrypoint, re.S).group(0)
    puerto = int(re.search(r"proxy_pass http://127\.0\.0\.1:(\d+);", bloque).group(1))
    with open(os.path.join(RAIZ, "configs", "oracle", "informe_statspack.py"),
              encoding="utf-8") as f:
        defecto = int(re.search(r'"PULSE_STATSPACK_PUERTO", "(\d+)"', f.read()).group(1))
    assert puerto == defecto
    assert puerto not in PUERTOS_AJENOS, f"{puerto} es el de {PUERTOS_AJENOS.get(puerto)}"
    assert str(puerto) not in re.findall(r"127\.0\.0\.1:(\d+)", entrypoint.replace(bloque, ""))



def _bloque_nginx(entrypoint, cabecera):
    bloque = re.search(re.escape(cabecera) + r".*?\n    \}", entrypoint, re.S)
    assert bloque, f"falta «{cabecera}» en entrypoint.sh"
    return bloque.group(0)


def test_statspack_deja_entrar_a_quien_puede_ver_los_dashboards_de_oracle():
    # Dos caminos de entrada (login por usuario): el de LIBRA pasa como hasta
    # ahora; una sesión de Grafana la valida Grafana (a través de pulse-config, que
    # la rota si hace falta), con el permiso de ver Oracle · Resumen (una cookie
    # cualquiera no basta)
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    statspack = _bloque_nginx(entrypoint, "location /statspack/ {")
    permiso = _bloque_nginx(entrypoint, "location = /_statspack_permiso {")
    assert "auth_request /_statspack_permiso;" in statspack
    assert 'proxy_set_header Cookie "";' in statspack
    assert "internal;" in permiso
    assert 'if (\\$pulse_camino = "libra")' in permiso and "return 204;" in permiso
    assert 'proxy_set_header X-WEBAUTH-USER "";' in permiso
    assert "proxy_set_header X-Pulse-Interno \\$pulse_secreto_interno;" in permiso
    assert "proxy_pass http://127.0.0.1:9180/_statspack_permiso;" in permiso

# ── Script de usuario (crear_usuario_pulse.sql) ──────────────────────────────

def comprobar_grant_statspack(texto):
    """Reglas PL/SQL de EDISA en el bloque del GRANT EXECUTE sobre PKG_SP_AWR_REPORT."""
    inicio = texto.index("DECLARE", texto.index("-- Informe Statspack de U_BDINFO"))
    bloque = texto[inicio:texto.index("\n/", inicio)]
    assert ":=" not in bloque[:bloque.index("BEGIN")]                    # 0038
    assert "AND ROWNUM = 1" in bloque and "IF v_existe = 1" in bloque   # 0013
    assert "EXECUTE IMMEDIATE v_sentencia;" in bloque                    # 0052
    assert "enquote_name(str => v_usuario, capitalize => FALSE)" in bloque  # 0039


def test_crear_usuario_pulse_grant_statspack_sigue_las_reglas_plsql_de_edisa():
    with open(os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql"),
              encoding="cp1252") as f:
        comprobar_grant_statspack(f.read())
