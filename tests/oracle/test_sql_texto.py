# Recolector del texto completo de las SQL (sql-texto) para Loki.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import base64
import json
import os
import re
import sys
import urllib.error
from datetime import datetime, timezone

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from informe_statspack import ErrorInforme  # noqa: E402
from sql_texto import (  # noqa: E402
    ESPERA_ERROR_S, ESPERA_MAX_S, MAX_BYTES, TAM_LOTE, Recolector, espera_siguiente,
    linea, parsear_textos, pendientes, script_texto, sql_ids_recientes,
)
import sql_texto  # noqa: E402

PULSE = {"nombre": "libra", "tipo": "pdb", "username": "PULSE_MON",
         "password": "p@ss/w", "url": "h:1521/S"}
ID1, ID2, ID3 = "abcd1234efgh5", "0123456789abc", "zzzzzzzzzzzzz"
AHORA = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def respuesta(*valores, label="sql_id"):
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {label: v}, "value": [0, "1"]} for v in valores]}}


class FalsoPrometheus:
    def __init__(self, sql_id=(), bloqueador=(), error=None):
        self.sql_id, self.bloqueador, self.error = sql_id, bloqueador, error
        self.consultas = []

    def __call__(self, promql):
        self.consultas.append(promql)
        if self.error:
            raise self.error
        if "bloqueador_sql_id" in promql:
            return respuesta(*self.bloqueador, label="bloqueador_sql_id")
        return respuesta(*self.sql_id)


def salida_textos(textos, fin=True):
    """Salida de sqlplus del script: {sql_id: (origen, texto)}."""
    lineas = ["Connected."]
    for sql_id, (origen, texto) in textos.items():
        datos = texto.encode("utf-8")
        lineas.append(f"LEN|{sql_id}|{origen}|{len(datos)}")
        for i in range(0, len(datos), 4500):
            lineas.append(f"TXT|{sql_id}|" + base64.b64encode(datos[i:i + 4500]).decode())
    if fin:
        buscados = sum(1 for origen, _ in textos.values() if origen == "statspack")
        lineas.append(f"BUSCADOS|{buscados}")
        lineas.append("FIN|")
    return "\n".join(lineas) + "\n"


class FalsoSqlplus:
    def __init__(self, textos=None, salida=None, codigo=0):
        self.textos = textos or {}
        self.salida = salida
        self.codigo = codigo
        self.scripts = []

    def __call__(self, script, timeout):
        self.scripts.append(script)
        if self.salida is not None:
            return self.codigo, self.salida
        return self.codigo, salida_textos(self.textos)


def recolector(tmp_path, prometheus, sqlplus, conexiones=None, reloj=None):
    ruta = tmp_path / "conexiones.json"
    ruta.write_text(json.dumps(conexiones or [PULSE]), encoding="utf-8")
    return Recolector(str(ruta), str(tmp_path / "sqltext"), prometheus, sqlplus, {},
                      reloj or (lambda: AHORA.timestamp()))


def lineas_log(tmp_path, bd="libra"):
    ruta = tmp_path / "sqltext" / f"sqltext-{bd}.log"
    if not ruta.exists():
        return []
    return [json.loads(x) for x in ruta.read_text(encoding="utf-8").splitlines()]


# ── Selección de sql_id ──────────────────────────────────────────────────────

def test_sql_ids_recientes_descarta_los_no_validos():
    prometheus = FalsoPrometheus(sql_id=(ID1, "-", "", "ABCDEFGHIJKLM", "x'or'1=1abcd"),
                                 bloqueador=(ID2, "-"))
    assert sql_ids_recientes(prometheus, "libra") == {ID1, ID2}
    assert all('database="libra"' in c for c in prometheus.consultas)
    assert any("oracledb_(top_sql|sesiones_detalle|sesion_bd|bloqueo)_" in c
               for c in prometheus.consultas)
    assert all("[10m]" in c for c in prometheus.consultas)


def test_pendientes_una_vez_al_dia():
    volcados = {ID1: "2026-12-16", ID2: "2026-12-15"}
    assert pendientes({ID1, ID2, ID3}, volcados, {}, "2026-12-16", AHORA.timestamp()) == [ID2, ID3]


def test_pendientes_reintento_como_mucho_cada_hora():
    ahora = AHORA.timestamp()
    fallos = {ID1: ahora - 1800, ID2: ahora - 3600}
    assert pendientes({ID1, ID2}, {}, fallos, "2026-12-16", ahora) == [ID2]


# ── Script de sqlplus ────────────────────────────────────────────────────────

def test_script_texto_marca_la_sesion_y_usa_binds():
    s = script_texto(PULSE, {}, [ID1, ID2])
    assert 'CONNECT PULSE_MON/"p@ss/w"@h:1521/S' in s
    assert "dbms_application_info.set_module(module_name => 'PULSE_SQL_TEXTO', action_name => NULL);" in s
    assert "WHERE q.sql_id = vt_ids(i)" in s
    assert "USING v_snap_desde, v_snap_hasta, vt_ids(i)" in s
    # La lista va en un único bind: el bloque PL/SQL es el mismo en cada pasada
    # (sin hard parse ni un cursor nuevo por lista) y se divide en PL/SQL
    assert f"VARIABLE v_lista VARCHAR2(4000) = '{ID1},{ID2}'" in s
    assert "v_lista := :v_lista;" in s and "tt_ids('" not in s
    otro = script_texto(PULSE, {}, [ID2])
    assert s[s.index("DECLARE"):] == otro[otro.index("DECLARE"):]
    assert s.count(ID1) == 1  # solo en la lista validada, nunca concatenado en una SQL
    with pytest.raises(ValueError):
        script_texto(PULSE, {}, ["x'||1||'abcd"])


def test_script_texto_sigue_las_reglas_plsql_de_edisa():
    s = script_texto(PULSE, {}, [ID1])
    assert "AND ROWNUM = 1" in s                                   # 0013
    assert "TO_CHAR(" in s                                         # 0034
    assert "dbms_lob.substr(lob_loc => " in s                      # 0039
    assert "EXECUTE IMMEDIATE v_sentencia" in s                    # 0052
    assert "JOIN" not in s.upper().replace("DBMS_OUTPUT", "")      # joins implícitos
    assert "WHEN OTHERS" not in s                                  # 0001


def test_script_texto_salta_si_otra_sesion_sigue_viva():
    # Si sqlplus se cortó, su PL/SQL sigue en la BD: no se lanza otro encima
    s = script_texto(PULSE, {}, [ID1])
    assert "ses.module = 'PULSE_SQL_TEXTO'" in s and "ses.status = 'ACTIVE'" in s
    assert "ses.username = USER" in s
    assert "dbms_output.put_line('OCUPADA|');" in s
    # La comprobación va antes de marcar la propia sesión
    assert s.index("ses.module = 'PULSE_SQL_TEXTO'") < s.index("dbms_application_info.set_module")


def test_script_texto_statspack_acotado_y_con_rango_en_binds():
    s = script_texto(PULSE, {}, [ID1])
    # Como mucho 20 búsquedas en Statspack por pasada (STATS$SQL_SUMMARY no
    # tiene índice por sql_id); el resto, en la siguiente. Lo que le queda a
    # la pasada llega en un bind y el bloque dice cuántas hizo
    assert "VARIABLE v_max_statspack NUMBER = 20\n" in s
    assert "v_max_statspack := :v_max_statspack;" in s
    assert "v_buscados < v_max_statspack" in s
    assert "dbms_output.put_line('BUSCADOS|' || TO_CHAR(v_buscados));" in s
    assert "c_max_statspack" not in s
    # Sin búsquedas restantes no se calcula el rango; los que no están en
    # memoria salen SALTADO (no son un fallo)
    assert "IF v_statspack = 2 AND v_max_statspack > 0 THEN" in s
    assert "dbms_output.put_line('SALTADO|' || vt_ids(i));" in s
    assert "VARIABLE v_max_statspack NUMBER = 0\n" in script_texto(PULSE, {}, [ID1], 0)
    for malo in (-1, 21, "5", 2.0):
        with pytest.raises(ValueError):
            script_texto(PULSE, {}, [ID1], malo)
    # El rango de snap_id se calcula antes, una vez, y va en binds
    assert "s.snap_id BETWEEN :desde AND :hasta" in s
    assert "- :snapshots" not in s
    assert "EXECUTE IMMEDIATE v_sentencia INTO v_snap_hasta;" in s


# ── Salida de sqlplus ────────────────────────────────────────────────────────

def test_parsear_textos_memoria_y_statspack():
    largo = "SELECT ñ " + "x" * 10000
    textos = parsear_textos(salida_textos({ID1: ("memoria", "SELECT 1 FROM dual"),
                                           ID2: ("statspack", largo)}))
    assert textos == {ID1: ("memoria", "SELECT 1 FROM dual", 18),
                      ID2: ("statspack", largo, len(largo.encode("utf-8")))}


def test_parsear_textos_base64_danado_o_sin_fin():
    for salida in (salida_textos({ID1: ("memoria", "SELECT 1")}, fin=False),
                   "LEN|" + ID1 + "|memoria|3\nTXT|" + ID1 + "|ab�=\nFIN|\n",
                   "LEN|" + ID1 + "|memoria|x\nFIN|\n"):
        with pytest.raises(ErrorInforme) as e:
            parsear_textos(salida)
        assert e.value.estado == 502


# ── Línea para Loki ──────────────────────────────────────────────────────────

def test_linea_tapa_credenciales():
    d = json.loads(linea("libra", ID1, "memoria", "ALTER USER x IDENTIFIED BY Secreto1", 35, AHORA))
    assert d["texto"] == "[sentencia de seguridad omitida]"
    assert d["credenciales_tapadas"] is True
    assert d == {"timestamp": "2026-12-16T10:00:00.000000Z", "database": "libra", "sql_id": ID1,
                 "origen": "memoria", "longitud": 35, "truncado": False,
                 "credenciales_tapadas": True, "texto": "[sentencia de seguridad omitida]"}


def test_linea_corta_en_limite_utf8():
    texto = "a" * (MAX_BYTES - 1) + "ñ" + "b" * 10
    d = json.loads(linea("libra", ID1, "memoria", texto, len(texto.encode("utf-8")), AHORA))
    assert MAX_BYTES == 200000
    assert d["texto"] == "a" * (MAX_BYTES - 1)
    assert d["truncado"] is True
    assert d["longitud"] == MAX_BYTES + 11


def test_linea_truncado_si_llego_cortado_de_la_bd():
    d = json.loads(linea("libra", ID1, "memoria", "SELECT", 300000, AHORA))
    assert d["truncado"] is True and d["longitud"] == 300000


# ── Pasadas ──────────────────────────────────────────────────────────────────

def test_pasada_escribe_y_guarda_estado(tmp_path):
    sqlplus = FalsoSqlplus({ID1: ("memoria", "SELECT 1 FROM dual")})
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    (d,) = lineas_log(tmp_path)
    assert (d["sql_id"], d["origen"], d["texto"]) == (ID1, "memoria", "SELECT 1 FROM dual")
    estado = json.loads((tmp_path / "sqltext" / "estado-libra.json").read_text(encoding="utf-8"))
    assert estado["volcados"] == {ID1: "2026-12-16"}
    # La segunda pasada del mismo día no vuelve a pedirlo
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    assert len(sqlplus.scripts) == 1 and len(lineas_log(tmp_path)) == 1


def test_pasada_sin_statspack_usa_solo_memoria(tmp_path):
    # El script decide por sí mismo si PERFSTAT es accesible: sin él, solo memoria
    s = script_texto(PULSE, {}, [ID1])
    assert "FROM all_tables t" in s and "t.owner = 'PERFSTAT'" in s
    assert "IF v_statspack = 2 AND v_max_statspack > 0 THEN" in s
    sqlplus = FalsoSqlplus({ID1: ("memoria", "SELECT 2 FROM dual")})
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    assert [d["origen"] for d in lineas_log(tmp_path)] == ["memoria"]


def test_pasada_no_repite_tras_ora_01017(tmp_path):
    sqlplus = FalsoSqlplus(salida="ERROR:\nORA-01017: invalid username/password\n", codigo=1)
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus)
    r.pasada()
    r.pasada()
    assert len(sqlplus.scripts) == 1
    assert lineas_log(tmp_path) == []


def test_pasada_reintenta_si_cambian_las_credenciales(tmp_path):
    sqlplus = FalsoSqlplus(salida="ORA-01017: invalid username/password\n", codigo=1)
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus)
    r.pasada()
    (tmp_path / "conexiones.json").write_text(json.dumps([dict(PULSE, password="nueva")]),
                                              encoding="utf-8")
    r.pasada()
    assert len(sqlplus.scripts) == 2


def test_pasada_con_prometheus_caido_no_falla(tmp_path):
    sqlplus = FalsoSqlplus()
    prometheus = FalsoPrometheus(error=urllib.error.URLError("conexión rechazada"))
    recolector(tmp_path, prometheus, sqlplus).pasada()
    assert sqlplus.scripts == [] and lineas_log(tmp_path) == []


def test_pasada_sin_texto_no_escribe_y_reintenta_en_una_hora(tmp_path):
    sqlplus = FalsoSqlplus({})
    ahora = [AHORA.timestamp()]
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus, reloj=lambda: ahora[0])
    r.pasada()
    assert lineas_log(tmp_path) == [] and len(sqlplus.scripts) == 1
    ahora[0] += 1800
    r.pasada()
    assert len(sqlplus.scripts) == 1
    ahora[0] += 1800
    r.pasada()
    assert len(sqlplus.scripts) == 2


def test_pasada_con_sesion_anterior_viva_no_hace_nada(tmp_path):
    sqlplus = FalsoSqlplus(salida="Connected.\nOCUPADA|\nFIN|\n")
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus)
    r.pasada()
    assert lineas_log(tmp_path) == []
    # No se apuntan fallos: en la siguiente pasada se vuelve a intentar
    r.pasada()
    assert len(sqlplus.scripts) == 2


def test_pasada_con_timeout_no_reintenta_esos_sql_id_en_una_hora(tmp_path):
    llamadas = []

    def lento(script, timeout):
        llamadas.append(script)
        raise ErrorInforme("La base de datos tarda demasiado en responder", "", 504)

    ahora = [AHORA.timestamp()]
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1, ID2)), lento,
                   reloj=lambda: ahora[0])
    r.pasada()
    estado = json.loads((tmp_path / "sqltext" / "estado-libra.json").read_text(encoding="utf-8"))
    assert set(estado["fallos"]) == {ID1, ID2}
    ahora[0] += 1800
    r.pasada()
    assert len(llamadas) == 1
    ahora[0] += 1800
    r.pasada()
    assert len(llamadas) == 2


def test_pasada_salta_cdb_y_conexiones_con_error(tmp_path):
    sqlplus = FalsoSqlplus()
    conexiones = [dict(PULSE, nombre="cdb1", tipo="cdb"), dict(PULSE, nombre="mala", error="x")]
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus, conexiones).pasada()
    assert sqlplus.scripts == []


def test_pasada_sin_conexiones_no_falla(tmp_path):
    r = Recolector(str(tmp_path / "no-existe.json"), str(tmp_path / "sqltext"),
                   FalsoPrometheus(sql_id=(ID1,)), FalsoSqlplus(), {}, lambda: 0)
    r.pasada()


# ── Despliegue ───────────────────────────────────────────────────────────────

def _leer(*ruta):
    with open(os.path.join(RAIZ, *ruta), encoding="utf-8") as f:
        return f.read()


def test_supervisor_dockerfile_y_rotacion():
    supervisor = _leer("supervisord.conf")
    bloque = supervisor[supervisor.index("[program:sql-texto]"):]
    bloque = bloque[:bloque.index("\n\n")]
    assert "command=/usr/bin/python3 -u /opt/oracle-exporter/sql_texto.py" in bloque
    assert "user=telemetry" in bloque
    assert 'NLS_LANG="AMERICAN_AMERICA.AL32UTF8"' in bloque
    dockerfile = _leer("Dockerfile")
    for fichero in ("sql_texto.py", "credenciales_sql.py"):
        assert f"/tmp/libra_pulse/configs/oracle/{fichero}" in dockerfile
    assert "/data/oracle-exporter/sqltext" in _leer("entrypoint.sh")
    # sqltext-<bd>.log lo rota sql_texto.py: el recorte con tail perdía líneas
    rotacion = _leer("configs", "oracle", "rotate-oracle-alert.sh")
    assert "sqltext-*.log" not in rotacion and "DIR_SQLTEXT" not in rotacion
    assert "alert-*.log" in rotacion


# ── Lotes: tope de línea de sqlplus ─────────────────────────────────────────

def _ids(n):
    return [f"{i:013x}" for i in range(n)]


def test_script_texto_linea_corta_con_el_lote_entero():
    # 200 ids en una línea daban ~2.840 caracteres: SP2-0027 en sqlplus <= 12.1
    s = script_texto(PULSE, {}, _ids(TAM_LOTE))
    assert max(len(x) for x in s.splitlines()) < 1000
    with pytest.raises(ValueError):
        script_texto(PULSE, {}, _ids(TAM_LOTE + 1))


def test_pasada_parte_la_lista_en_lotes(tmp_path):
    ids = _ids(120)
    sqlplus = FalsoSqlplus({i: ("memoria", "SELECT 1 FROM dual") for i in ids})
    recolector(tmp_path, FalsoPrometheus(sql_id=ids), sqlplus).pasada()
    assert len(sqlplus.scripts) == 3
    assert len(lineas_log(tmp_path)) == 120


class SqlplusConStatspack:
    """Hace lo que el bloque PL/SQL: ninguno está en memoria y busca en
    Statspack hasta el v_max_statspack del script; los demás, SALTADO.
    Con `sin_texto`, los buscados tampoco están en Statspack."""
    def __init__(self, error_en=(), sin_texto=False):
        self.maximos, self.error_en, self.sin_texto = [], set(error_en), sin_texto
        self.buscados = []

    def __call__(self, script, timeout):
        maximo = int(re.search(r"^VARIABLE v_max_statspack NUMBER = (\d+)$", script, re.M).group(1))
        self.maximos.append(maximo)
        if len(self.maximos) in self.error_en:
            return 1, "SP2-0310: unable to open file\n"
        ids = re.search(r"^VARIABLE v_lista VARCHAR2\(4000\) = '([^']*)'$", script, re.M).group(1)
        ids = ids.split(",")
        self.buscados.append(ids[:maximo])
        if self.sin_texto:
            salida = salida_textos({}).replace("BUSCADOS|0", f"BUSCADOS|{len(ids[:maximo])}")
        else:
            salida = salida_textos({i: ("statspack", "SELECT 1 FROM dual") for i in ids[:maximo]})
        saltados = "".join(f"SALTADO|{i}\n" for i in ids[maximo:])
        return 0, salida.replace("FIN|", saltados + "FIN|")


def test_pasada_statspack_como_mucho_20_entre_todos_los_lotes(tmp_path):
    # Con 4 lotes, 20 por bloque eran 80 búsquedas (~0,5 s cada una) cada 5 min
    sqlplus = SqlplusConStatspack()
    recolector(tmp_path, FalsoPrometheus(sql_id=_ids(4 * TAM_LOTE)), sqlplus).pasada()
    assert sqlplus.maximos == [20, 0, 0, 0]
    assert len(lineas_log(tmp_path)) == 20


def test_pasada_statspack_pasa_lo_que_sobra_al_siguiente_lote(tmp_path):
    # El primer lote solo hace 7 búsquedas: al siguiente le quedan 13
    class Parcial(SqlplusConStatspack):
        def __call__(self, script, timeout):
            if not self.maximos:
                self.maximos.append(20)
                ids = re.search(r"v_lista VARCHAR2\(4000\) = '([^']*)'", script).group(1).split(",")
                return 0, salida_textos({i: ("statspack", "SELECT 1") for i in ids[:7]})
            return super().__call__(script, timeout)
    sqlplus = Parcial()
    recolector(tmp_path, FalsoPrometheus(sql_id=_ids(3 * TAM_LOTE)), sqlplus).pasada()
    assert sqlplus.maximos == [20, 13, 0]


def test_pasada_statspack_lote_con_error_gasta_lo_que_pudo_buscar(tmp_path):
    # No se sabe cuántas hizo el lote que falló: se dan por gastadas
    sqlplus = SqlplusConStatspack(error_en={1})
    recolector(tmp_path, FalsoPrometheus(sql_id=_ids(2 * TAM_LOTE)), sqlplus).pasada()
    assert sqlplus.maximos == [20, 0]


def test_pasada_statspack_presupuesto_nuevo_en_cada_pasada(tmp_path):
    # Los que no se buscaron vuelven a pedirse pasada la hora de reintento
    instantes = iter([AHORA.timestamp(), AHORA.timestamp() + 2 * 3600])
    sqlplus = SqlplusConStatspack()
    rec = recolector(tmp_path, FalsoPrometheus(sql_id=_ids(2 * TAM_LOTE)), sqlplus,
                     reloj=lambda: next(instantes))
    rec.pasada()
    rec.pasada()
    assert sqlplus.maximos == [20, 0, 20, 0]


def test_pasada_statspack_los_no_buscados_vuelven_en_la_siguiente_pasada(tmp_path):
    # 60 sql_id fuera de memoria y sin texto en Statspack: cada pasada busca 20
    # y los no buscados (SALTADO) no esperan la hora de reintento
    ids = _ids(60)
    ahora = [AHORA.timestamp()]
    sqlplus = SqlplusConStatspack(sin_texto=True)
    rec = recolector(tmp_path, FalsoPrometheus(sql_id=ids), sqlplus, reloj=lambda: ahora[0])
    for _ in range(3):
        rec.pasada()
        ahora[0] += 300
    buscados = [i for lote in sqlplus.buscados for i in lote]
    assert len(buscados) == 60 and set(buscados) == set(ids)
    estado = json.loads((tmp_path / "sqltext" / "estado-libra.json").read_text(encoding="utf-8"))
    assert set(estado["fallos"]) == set(ids)
    # ya buscados todos: hasta dentro de una hora no se vuelven a pedir
    n = len(sqlplus.maximos)
    rec.pasada()
    assert len(sqlplus.maximos) == n


def test_pasada_baraja_los_pendientes_en_cada_pasada(tmp_path):
    # Ordenados por sql_id, los primeros sin texto gastaban siempre las búsquedas
    vistos = []
    sqlplus = SqlplusConStatspack()
    ruta = tmp_path / "conexiones.json"
    ruta.write_text(json.dumps([PULSE]), encoding="utf-8")
    rec = Recolector(str(ruta), str(tmp_path / "sqltext"), FalsoPrometheus(sql_id=_ids(60)),
                     sqlplus, {}, lambda: AHORA.timestamp(),
                     barajar=lambda l: (vistos.append(list(l)), l.reverse()))
    rec.pasada()
    assert vistos == [sorted(_ids(60))]
    assert sqlplus.buscados[0] == sorted(_ids(60), reverse=True)[:20]


def test_parsear_saltados():
    assert sql_texto.parsear_saltados(f"Connected.\nSALTADO|{ID1}\nSALTADO|mal\nFIN|\n") == {ID1}


def test_parsear_buscados():
    assert sql_texto.parsear_buscados("Connected.\nBUSCADOS|7\nFIN|\n") == 7
    with pytest.raises(ErrorInforme):
        sql_texto.parsear_buscados("Connected.\nFIN|\n")


# ── Errores persistentes que no son timeout ─────────────────────────────────

def test_espera_siguiente_crece_hasta_un_dia():
    assert espera_siguiente(None, ESPERA_ERROR_S) == ESPERA_ERROR_S
    assert espera_siguiente(ESPERA_ERROR_S, ESPERA_ERROR_S) == 2 * ESPERA_ERROR_S
    assert espera_siguiente(ESPERA_MAX_S, ESPERA_ERROR_S) == ESPERA_MAX_S


def test_pasada_error_sp2_espera_cada_vez_mas(tmp_path):
    sqlplus = FalsoSqlplus(salida="SP2-0027: Input is too long (> 2499 characters) - line ignored\n",
                           codigo=1)
    ahora = [AHORA.timestamp()]
    r = recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus, reloj=lambda: ahora[0])
    r.pasada()
    assert len(sqlplus.scripts) == 1
    ahora[0] += ESPERA_ERROR_S - 1     # antes de 10 min, no
    r.pasada()
    assert len(sqlplus.scripts) == 1
    ahora[0] += 1                      # a los 10 min, sí; y ahora espera 20
    r.pasada()
    assert len(sqlplus.scripts) == 2
    ahora[0] += 2 * ESPERA_ERROR_S - 1
    r.pasada()
    assert len(sqlplus.scripts) == 2
    ahora[0] += 1
    r.pasada()
    assert len(sqlplus.scripts) == 3
    estado = json.loads((tmp_path / "sqltext" / "estado-libra.json").read_text(encoding="utf-8"))
    assert estado["esperas"][ID1] == 4 * ESPERA_ERROR_S


def test_pasada_lote_malo_no_bloquea_a_los_demas(tmp_path):
    malos, buenos = _ids(TAM_LOTE), [f"z{i:012x}" for i in range(3)]
    textos = {i: ("memoria", "SELECT 2 FROM dual") for i in buenos}

    def sqlplus(script, timeout):
        if malos[0] in script:
            return 1, "SP2-0042: unknown command\n"
        return 0, salida_textos({i: textos[i] for i in buenos if i in script})

    prometheus = FalsoPrometheus(sql_id=malos)
    r = recolector(tmp_path, prometheus, sqlplus)
    r.pasada()
    # En la siguiente pasada llegan SQL nuevas: los malos esperan y no las tapan
    prometheus.sql_id = malos + buenos
    r.pasada()
    assert {x["sql_id"] for x in lineas_log(tmp_path)} == set(buenos)


def test_pasada_error_en_un_lote_sigue_con_los_demas(tmp_path):
    ids = _ids(TAM_LOTE + 2)
    llamadas = []

    def sqlplus(script, timeout):
        llamadas.append(script)
        if len(llamadas) == 1:
            return 1, "SP2-0042: unknown command\n"
        return 0, salida_textos({i: ("memoria", "x") for i in ids if i in script})

    recolector(tmp_path, FalsoPrometheus(sql_id=ids), sqlplus).pasada()
    assert len(llamadas) == 2 and len(lineas_log(tmp_path)) == 2


def test_pasada_timeout_no_sigue_con_mas_lotes(tmp_path):
    llamadas = []

    def lento(script, timeout):
        llamadas.append(script)
        raise ErrorInforme("La base de datos tarda demasiado en responder", "", 504)

    recolector(tmp_path, FalsoPrometheus(sql_id=_ids(2 * TAM_LOTE)), lento).pasada()
    # Su PL/SQL sigue en la BD: el siguiente lote solo encontraría OCUPADA
    assert len(llamadas) == 1


def test_estado_antiguo_sin_esperas(tmp_path):
    (tmp_path / "sqltext").mkdir()
    (tmp_path / "sqltext" / "estado-libra.json").write_text(
        json.dumps({"volcados": {}, "fallos": {ID1: AHORA.timestamp() - 3600}}), encoding="utf-8")
    sqlplus = FalsoSqlplus({ID1: ("memoria", "x")})
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    assert len(lineas_log(tmp_path)) == 1


# ── Rotación de sqltext-<bd>.log ────────────────────────────────────────────

def test_rotacion_renombra_sin_perder_ni_repetir(tmp_path, monkeypatch):
    monkeypatch.setattr(sql_texto, "MAX_LOG_BYTES", 100)
    dir_salida = tmp_path / "sqltext"
    dir_salida.mkdir()
    viejo = dir_salida / "sqltext-libra.log"
    viejo.write_text("x" * 101 + "\n", encoding="utf-8")
    sqlplus = FalsoSqlplus({ID1: ("memoria", "SELECT 1 FROM dual")})
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    # El fichero anterior se conserva entero en .1 y el nuevo solo trae lo nuevo
    assert (dir_salida / "sqltext-libra.log.1").read_text(encoding="utf-8") == "x" * 101 + "\n"
    assert [x["sql_id"] for x in lineas_log(tmp_path)] == [ID1]


def test_rotacion_no_toca_un_fichero_pequeno(tmp_path):
    dir_salida = tmp_path / "sqltext"
    dir_salida.mkdir()
    (dir_salida / "sqltext-libra.log").write_text('{"sql_id": "previo"}\n', encoding="utf-8")
    sqlplus = FalsoSqlplus({ID1: ("memoria", "x")})
    recolector(tmp_path, FalsoPrometheus(sql_id=(ID1,)), sqlplus).pasada()
    assert [x["sql_id"] for x in lineas_log(tmp_path)] == ["previo", ID1]
    assert not (dir_salida / "sqltext-libra.log.1").exists()
