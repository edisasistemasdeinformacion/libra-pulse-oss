# Métricas del exporter para el dashboard Oracle · Statspack.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re
import tomllib

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")

NUEVAS = {
    "eventos": (["evento", "clase"], "1m"),
    "segmento_estadistica": (["propietario", "objeto", "subobjeto", "tipo", "estadistica"], "5m"),
    "fichero_es": (["tablespace", "fichero", "tipo"], "5m"),
    "latch": (["latch"], "5m"),
    "undo": ([], "5m"),
    "libreria": (["espacio"], "5m"),
}

COLUMNAS = {
    "eventos": {"esperas", "tiempo_us", "timeouts"},
    "segmento_estadistica": {"valor"},
    "fichero_es": {"lecturas", "escrituras", "bloques_leidos", "bloques_escritos",
                   "tiempo_lectura_cs", "tiempo_escritura_cs"},
    "latch": {"peticiones", "fallos", "sleeps", "tiempo_espera_us"},
    "undo": {"bloques", "transacciones", "consulta_max_seg", "errores_snapshot_too_old",
             "errores_sin_espacio"},
    "libreria": {"peticiones", "aciertos", "pins", "pin_aciertos", "recargas", "invalidaciones"},
}


def _texto():
    with open(TOML, encoding="utf-8") as f:
        return f.read()


def _metricas():
    return tomllib.loads(_texto())["metric"]


def _metrica(context):
    encontradas = [m for m in _metricas() if m["context"] == context]
    assert len(encontradas) == 1, context
    return encontradas[0]


def _grupo_instancia(context):
    """True si el [[metric]] de ese context lleva «# grupo: instancia» encima."""
    texto = _texto()
    m = re.search(r'\[\[metric\]\]\s*\ncontext = "' + context + '"', texto)
    assert m, context
    previas = texto[:m.start()].rstrip("\n").split("\n")[-2:]
    return "# grupo: instancia" in previas


@pytest.mark.parametrize("context", NUEVAS)
def test_metrica_nueva_con_sus_labels_e_intervalo(context):
    m = _metrica(context)
    labels, intervalo = NUEVAS[context]
    assert m.get("labels", []) == labels
    assert m["scrapeinterval"] == intervalo
    assert set(m["metricsdesc"]) == COLUMNAS[context]
    assert m["querytimeout"] == "10s"


def test_latch_va_al_grupo_instancia():
    assert _grupo_instancia("latch")


def test_las_demas_nuevas_se_leen_en_cada_pdb():
    for context in NUEVAS:
        if context != "latch":
            assert not _grupo_instancia(context), context


def test_sqls_nuevas_siguen_las_reglas_de_edisa():
    for context in NUEVAS:
        sql = _metrica(context)["request"]
        assert not re.search(r"\bJOIN\b|\bON\b", sql, re.IGNORECASE), context
        assert "*" not in re.sub(r"COUNT\(\*\)", "", sql), context
        assert not re.search(r"\bgv\$|dba_hist|v\$active_session", sql, re.IGNORECASE), context


def test_sysstat_trae_las_estadisticas_de_eficiencia():
    sql = _metrica("sysstat")["request"]
    for nombre, etiqueta in (("consistent gets", "consistent_gets"),
                             ("db block gets", "db_block_gets"),
                             ("physical reads cache", "lecturas_fisicas_cache"),
                             ("parse time cpu", "parse_cpu_cs"),
                             ("parse time elapsed", "parse_total_cs"),
                             ("sorts (memory)", "ordenaciones_memoria"),
                             ("sorts (disk)", "ordenaciones_disco")):
        assert f"'{nombre}', '{etiqueta}'" in sql, nombre
        assert sql.count(f"'{nombre}'") == 2, nombre  # en el DECODE y en el IN


def test_top_sql_une_cinco_clasificaciones_y_las_llamadas_pl_sql_hasta_120():
    sql = _metrica("top_sql")["request"]
    # Ordenan las sumas ya calculadas en la vista g (sin los esquemas de Oracle)
    for columna, alias in (("elapsed_time", "segundos"), ("cpu_time", "cpu_segundos"),
                           ("buffer_gets", "lecturas_logicas"), ("disk_reads", "lecturas_fisicas"),
                           ("executions", "ejecuciones")):
        assert re.search(r"SUM\(q\." + columna + r"\)[^\n]* " + alias + ",", sql), columna
        assert re.search(r"ROW_NUMBER\(\) OVER \(ORDER BY g\." + alias + r" DESC\)", sql), alias
    assert "<= 20" in sql
    # sexta: los 20 PL/SQL (command_type 47) con más tiempo
    assert "ROWNUM <= 120" in sql


def test_top_sql_conserva_su_filtro_de_15_minutos():
    assert "SYSDATE - 15 / 1440" in _metrica("top_sql")["request"]


def test_cabecera_ya_no_prohibe_el_texto_de_sql():
    texto = _texto()
    cabecera = texto[:texto.index("[[metric]]")]
    assert "Nada de texto de SQL" not in cabecera
    assert "Loki" in cabecera


def test_segmentos_sin_series_duplicadas():
    # Revisión final: tras un TRUNCATE o MOVE, V$SEGSTAT tiene dos filas del
    # mismo obj# (cambia dataobj#), y los objetos ya borrados no tienen nombre:
    # se agrupa por obj# y el objeto sin nombre lleva su número.
    r = _metrica("segmento_estadistica")["request"]
    assert "SUM(s.value)" in r and "GROUP BY s.obj#, s.statistic_name" in r
    assert "'#' || TO_CHAR(t.obj#)" in r


def test_undo_lee_el_ultimo_intervalo_cerrado():
    # Revisión final: la fila más reciente de V$UNDOSTAT es el intervalo en
    # curso (a medias); se lee la anterior, cada 5 min para no saltarse ninguna.
    m = _metrica("undo")
    assert m["scrapeinterval"] == "5m"
    assert "ROW_NUMBER() OVER (ORDER BY x.end_time DESC)" in m["request"]
    assert "u.n = 2" in m["request"]


@pytest.mark.parametrize("context", ["sql_texto", "top_sql"])
def test_label_texto_omite_las_sentencias_de_seguridad(context):
    # Review de la PR #53: el label texto (150 caracteres, 30 días en
    # Prometheus) no tapa nada tras IDENTIFIED BY; esas sentencias se omiten.
    r = _metrica(context)["request"]
    assert "'[sentencia de seguridad omitida]'" in r
    assert "IDENTIFIED[[:space:]]+BY" in r and "ADMINISTER[[:space:]]+KEY" in r
    assert "DATABASE[[:space:]]+LINK" in r and "(CREATE|ALTER)[[:space:]]+USER" in r
    # Review adversarial: los comentarios se quitan antes de decidir
    assert "REGEXP_LIKE(REGEXP_REPLACE(" in r and "GRANT[[:space:]]" in r


def _cadena_sql(expr):
    """Valor de una concatenación SQL de literales y CHR(n): 'a' || CHR(39) || 'b'."""
    valor = ""
    for parte in expr.split(" || "):
        m = re.fullmatch(r"CHR\((\d+)\)", parte)
        valor += chr(int(m.group(1))) if m else parte[1:-1].replace("''", "'")
    return valor


def _sin_comentarios(context, texto):
    """texto_sc: el texto sin comentarios, con la regex del TOML que salta literales e identificadores."""
    r = _metrica(context)["request"]
    m = re.search(r"CASE WHEN INSTR\((\w)\.texto_bd, '--'\) > 0 OR INSTR\(\1\.texto_bd, '/\*'\) > 0 "
                  r"THEN REGEXP_REPLACE\(\1\.texto_bd, (.+?), '\\1 ', 1, 0, 'n'\) ELSE \1\.texto_bd END texto_sc", r)
    assert m, "no se encuentra el texto sin comentarios (texto_sc)"
    if "--" not in texto and "/*" not in texto:
        return texto
    patron = _cadena_sql(m.group(2)).replace("[^[{(<]", r"[^\[{(<]")
    return re.sub(patron, lambda x: (x.group(1) or "") + " ", texto, flags=re.S)


def _omite(context, sql):
    """Si la CASE del label texto omitiría la SQL, evaluada en Python sobre las regex del TOML."""
    r = _metrica(context)["request"]
    m = re.search(r"CASE WHEN REGEXP_LIKE\(REGEXP_REPLACE\(y\.texto_bd, (.+?), ' ', 1, 0, 'n'\), "
                  r"'([^']+)', 'in'\) THEN '\[sentencia de seguridad omitida\]' "
                  r"WHEN REGEXP_LIKE\(y\.texto_sc, '\2', 'in'\) THEN '\[sentencia de seguridad omitida\]'", r)
    assert m, "no se encuentra la CASE del label texto"
    texto = sql[:600]
    patron = re.compile(m.group(2).replace("[[:space:]]", r"\s"), re.I | re.S)
    if patron.search(re.sub(_cadena_sql(m.group(1)), " ", texto, flags=re.S)):
        return True
    return bool(patron.search(_sin_comentarios(context, texto)))


# Issue #55 (c): un identificador "…" o un literal '…' con -- o /* dentro no
# borra parte del texto real antes de decidir la omisión (validado con las
# mismas regex en Oracle 19c, DESAENTORNO, 16-12-2026).
@pytest.mark.parametrize("context", ["sql_texto", "top_sql"])
@pytest.mark.parametrize("sql,omitida", [
    ('SELECT "A--B" FROM t; ALTER USER u IDENTIFIED BY x', True),
    ("SELECT '--' FROM t; CREATE USER u IDENTIFIED BY x", True),
    ("SELECT 'a--b' FROM t WHERE c IDENTIFIED BY x", True),
    ("SELECT '/*' a, \"/*\" b FROM t IDENTIFIED BY x --*/", True),
    ("SELECT 'it''s --' c FROM t WHERE x IDENTIFIED/**/BY y", True),
    # Comentarios dentro del SQL dinámico: se siguen quitando
    ("BEGIN EXECUTE IMMEDIATE 'SET ROLE r IDENTIFIED/**/BY x'; END;", True),
    # Comentarios de verdad: no cuentan
    ("SELECT /* IDENTIFIED BY */ a FROM t", False),
    ("SELECT a FROM t -- ALTER USER", False),
    ("SELECT c.nombre FROM clientes c WHERE c.ciudad = 'Vigo'", False),
])
def test_label_texto_quita_comentarios_sin_tocar_literales_ni_identificadores(context, sql, omitida):
    assert _omite(context, sql) == omitida


def _enmascarar(context, sql):
    """Primer paso del ELSE del label texto (literales a '?'), evaluado en Python con la regex del TOML."""
    r = _metrica(context)["request"]
    m = re.search(r"REPLACE\(REGEXP_REPLACE\(y\.texto_sc, (.+?), "
                  r"'\\1' \|\| CHR\(39\) \|\| '\?' \|\| CHR\(39\), 1, 0, 'n'\), "
                  r"'\"' \|\| CHR\(39\) \|\| '\?' \|\| CHR\(39\), '\"'\)", r)
    assert m, "no se encuentra el enmascarado de literales del label texto"
    patron = _cadena_sql(m.group(1)).replace("[^[{(<]", r"[^\[{(<]")
    texto = re.sub(patron, lambda x: (x.group(1) or "") + "'?'", _sin_comentarios(context, sql[:600]), flags=re.S)
    return texto.replace("\"'?'", "\"")


def _label_texto(context, sql):
    """El label texto completo, evaluado en Python: sin comentarios, literales y números a ?, espacios juntos."""
    if _omite(context, sql):
        return "[sentencia de seguridad omitida]"
    texto = re.sub(r'([^A-Za-z0-9_$#:."])[0-9]+([.][0-9]+)?', r"\1?", _enmascarar(context, sql))
    return re.sub(r"\s+", " ", texto).strip()[:150]


# Review Oracle de la PR #95: un apóstrofo en un comentario desfasaba el
# enmascarado y dejaba a la vista los literales de detrás (un NIF y un IBAN en
# DESAENTORNO). Los comentarios se quitan antes, saltando literales,
# identificadores y q'[...]'. Las pistas /*+ ... */ también se van.
COMENTARIOS = [
    ("SELECT /* don't touch */ a FROM t WHERE nif = 'B12345678' AND iban = 'ES7600'",
     "SELECT a FROM t WHERE nif = '?' AND iban = '?'"),
    ("SELECT a FROM t WHERE x = 1 -- it's\nAND nif = 'B12345678'",
     "SELECT a FROM t WHERE x = ? AND nif = '?'"),
    ("SELECT a FROM t -- it's", "SELECT a FROM t"),
    ("SELECT /*+ INDEX(t i) */ a FROM t WHERE c = 'x'", "SELECT a FROM t WHERE c = '?'"),
    ("x := q'[a -- b]' || 'tok' /* it's */ || 'sec'", "x := '?' || '?' || '?'"),
    ("SELECT '/* x' a FROM t WHERE c = 'sec' -- it's", "SELECT '?' a FROM t WHERE c = '?'"),
    ('SELECT "A--B" FROM t WHERE p = \'sec\' /* o\'k */', 'SELECT "A--B" FROM t WHERE p = \'?\''),
    ("SELECT 'it''s' a /* no's */ FROM t WHERE c = 'x'", "SELECT '?' a FROM t WHERE c = '?'"),
    ("SELECT a /* sin cerrar it's", "SELECT a"),
]


@pytest.mark.parametrize("context", ["sql_texto", "top_sql"])
@pytest.mark.parametrize("sql,esperado", COMENTARIOS)
def test_label_texto_comentario_con_apostrofo_no_desfasa_el_enmascarado(context, sql, esperado):
    assert _label_texto(context, sql) == esperado


def _label_texto_oracle_sql(context):
    """SELECT del label texto del TOML sobre :texto (alias y, texto_bd y texto_sc), para Oracle."""
    r = _metrica(context)["request"]
    ini = r.index("NVL(CASE WHEN REGEXP_LIKE(REGEXP_REPLACE(y.texto_bd")
    fin = re.compile(r", '(-|Texto no disponible)'\) texto,").search(r, ini)
    caso = r[ini:fin.start() + len(fin.group(0)) - len(" texto,")]
    m = re.search(r"CASE WHEN INSTR\((\w)\.texto_bd, '--'\).+? END texto_sc", r)
    sc = m.group(0).replace(m.group(1) + ".texto_bd", "z.texto_bd")
    return f"SELECT {caso} FROM (SELECT z.texto_bd, {sc} FROM (SELECT :texto texto_bd FROM dual) z) y"


@pytest.mark.skipif(not os.environ.get("PULSE_TEST_ORACLE_DSN"), reason="sin PULSE_TEST_ORACLE_DSN")
@pytest.mark.parametrize("context", ["sql_texto", "top_sql"])
@pytest.mark.parametrize("sql,esperado", COMENTARIOS)
def test_label_texto_comentario_con_apostrofo_en_oracle(context, sql, esperado):
    oracledb = pytest.importorskip("oracledb")
    with oracledb.connect(os.environ["PULSE_TEST_ORACLE_DSN"]) as con:
        assert con.cursor().execute(_label_texto_oracle_sql(context), texto=sql).fetchone()[0] == esperado


# Hallazgo de la PR #85: un identificador con apóstrofo o un q'[...]' con
# comillas dentro desfasaban las comillas del enmascarado y dejaban a la vista
# el contenido de un literal (validado en Oracle 19c, DESAENTORNO, 16-12-2026).
@pytest.mark.parametrize("context", ["sql_texto", "top_sql"])
@pytest.mark.parametrize("sql,esperado", [
    ("SELECT \"it's\" FROM t WHERE pwd = 'secreto'", "SELECT \"it's\" FROM t WHERE pwd = '?'"),
    ("x := q'[a 'b' c]' || 'tok'", "x := '?' || '?'"),
    ("x := q'{it's}' || q'(o'k)' || q'<a'b>' || q'!x'y!' || nq'#z'w#'",
     "x := '?' || '?' || '?' || '?' || '?'"),
    ("SELECT 'it''s' a, \"B\" FROM t WHERE c = 'x'", "SELECT '?' a, \"B\" FROM t WHERE c = '?'"),
    # Cortes a 600 caracteres: lo que queda abierto se tapa hasta el final
    ("SELECT 'sin cierre", "SELECT '?'"),
    ("SELECT \"sin cierre", "SELECT '?'"),
    ("WHERE a = q'[sin cierre", "WHERE a = '?'"),
    ("SELECT N'nac', \"Q\" FROM t", "SELECT N'?', \"Q\" FROM t"),
])
def test_label_texto_enmascara_sin_desfasar_las_comillas(context, sql, esperado):
    assert _enmascarar(context, sql) == esperado
